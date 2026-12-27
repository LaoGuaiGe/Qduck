"""QDuck V2 raw target inference. The caller retains the existing fall detector, 50 Hz timing and 0.55 target filter."""
import json
from pathlib import Path
import numpy as np
import onnxruntime as ort
DETECT,HOLD,GETUP,STAND=range(4)

NAMES=('fall_gx', 'fall_side', 'fall_up', 'fall_pitch_rate', 'fall_roll_rate', 'fall_yaw_rate', 'getup_side', 'getup_up', 'capture_gx', 'capture_side', 'capture_up', 'capture_pitch_rate', 'capture_roll_rate', 'capture_yaw_rate', 'max_pitch_rate', 'max_roll_rate', 'capture_hip_pitch', 'capture_knee', 'capture_ankle', 'capture_hip_speed', 'capture_knee_speed', 'capture_ankle_speed')

class FallContext:
    def __init__(self,n):
        self.previous=np.full(n,-1,dtype=int)
        self.rear=np.zeros(n,dtype=bool)
        self.rolled=np.zeros(n,dtype=bool)
    def update(self,obs,phase):
        g=obs[:,3:6]
        g=g/np.linalg.norm(g,axis=1,keepdims=True).clip(min=1e-6)
        entering_hold=(phase==HOLD)&(self.previous!=HOLD)
        entering_getup=(phase==GETUP)&(self.previous!=GETUP)
        self.rear[entering_hold]=g[entering_hold,0]<-.55
        self.rolled[entering_hold]=False
        self.rolled[entering_getup]=self.rear[entering_getup]&(np.abs(g[entering_getup,1])>.72)
        self.previous[:]=phase
        return self.rolled

class Signals:
    def __init__(self,n):
        self.prev=np.full(n,-1,dtype=int);self.ready=np.zeros(n,dtype=bool)
        self.value=np.zeros((n,len(NAMES)),dtype="f")
    def update(self,obs,p):
        g=obs[:,3:6];g=g/np.linalg.norm(g,axis=1,keepdims=True).clip(min=1e-6)
        newhold=(p==HOLD)&(p!=self.prev);newget=(p==GETUP)&(p!=self.prev)
        self.value[newhold]=0.;self.ready[newhold]=False
        self.value[newhold,:6]=np.column_stack((g[:,0],np.abs(g[:,1]),-g[:,2],obs[:,1],np.abs(obs[:,0]),np.abs(obs[:,2])))[newhold]
        self.value[newget,6:8]=np.column_stack((np.abs(g[:,1]),-g[:,2]))[newget]
        waiting=(p==GETUP)&~self.ready
        self.value[waiting,14:16]=np.maximum(self.value[waiting,14:16],np.abs(obs[waiting][:,[1,0]]))
        hit=waiting&(-g[:,2]>=.80)
        if hit.any():
            self.value[hit,8:14]=np.column_stack((g[:,0],np.abs(g[:,1]),-g[:,2],obs[:,1],np.abs(obs[:,0]),np.abs(obs[:,2])))[hit]
            joint=obs[:,6:20];speed=obs[:,20:34]
            # Average sagittal angles after mirroring left and right axes. The same
            # runtime joint signs and order are used for velocity and position.
            self.value[hit,16:]=(.5*np.column_stack((joint[:,2]-joint[:,11],joint[:,3]-joint[:,12],joint[:,4]-joint[:,13],speed[:,2]-speed[:,11],speed[:,3]-speed[:,12],speed[:,4]-speed[:,13])))[hit]
            self.ready[hit]=True
        self.prev[:]=p
        return hit

def matches(values,rule):
    active=np.ones(len(values),dtype=bool)
    for test in rule["conditions"]:
        value=values[:,NAMES.index(test["feature"])]
        active &= value<=test["threshold"] if test["side"]=="le" else value>test["threshold"]
    return active

class ReadyGate:
    def __init__(self,n,limit,span=8):
        self.limit=float(limit);self.span=span
        self.history=np.full((n,span),-1.,dtype="f")
        self.front=np.zeros(n,dtype=bool);self.prev=np.full(n,-1,dtype=int)
        self.allowed=np.ones(n,dtype=bool)
    def step(self,x,phase):
        g=x[:,3:6];gx=g[:,0]/np.linalg.norm(g,axis=1).clip(min=1e-6)
        hold=(phase==HOLD)&(phase!=self.prev)
        self.front[hold]=gx[hold]>.55
        get=phase==GETUP
        self.history[~get]=-1.
        self.history[:,:-1]=self.history[:,1:].copy()
        self.history[:,-1]=np.where(get,gx,-1.)
        self.allowed=~(get&self.front&(self.history.max(1)>self.limit))
        self.prev[:]=phase
        return self.allowed

class RecoveryPolicy:
    def __init__(self,directory):
        path=Path(directory)
        self.spec=json.loads((path/"roles.json").read_text())
        self.rule=self.spec.get("braking_rule")
        opt=ort.SessionOptions()
        opt.inter_op_num_threads=opt.intra_op_num_threads=1
        self.models={}
        for name,role in self.spec["roles"].items():
            if role["file"].endswith(".onnx"):
                self.models[name]=ort.InferenceSession(str(path/role["file"]),opt,providers=["CPUExecutionProvider"])
        self.reset()
    def reset(self):
        spec=self.spec["front_handoff"]
        self.handoff=ReadyGate(1,spec["limit"],spec["span"])
        self.getup_handoff_ready=True
        self.state=FallContext(1)
        self.signals=Signals(1)
        self.braked=False
        self.last_role=None
    def step(self,observation,phase):
        obs=np.asarray(observation,dtype="f").reshape(1,61)
        p=np.array([phase],dtype=int)
        self.getup_handoff_ready=bool(self.handoff.step(obs,p)[0])
        if p[0]==HOLD and self.signals.prev[0]!=HOLD:self.braked=False
        crossed=self.signals.update(obs,p)
        if crossed[0] and self.rule:self.braked=bool(matches(self.signals.value,self.rule)[0])
        rear=bool(self.state.update(obs,p)[0])
        if phase==GETUP:
            role=("expert" if not self.rule or self.braked else "base_rear") if rear else "PARENT"
        elif phase==STAND:role="STAY"
        else:role="WALK"
        self.last_role=role
        model=self.models[role]
        return model.run(None,{model.get_inputs()[0].name:obs})[0][0]
