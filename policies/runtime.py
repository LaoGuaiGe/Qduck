"""Board-observation motion interface for a requested body twist and a 50 Hz control clock."""
import json
from pathlib import Path
import numpy as np
import onnxruntime as ort

DIRECTIONS=("balance","forward","backward","left","right","turn-left","turn-right")
TARGETS=np.array([[0,0,0],[.30,0,0],[-.20,0,0],[0,.15,0],[0,-.15,0],[0,0,.45],[0,0,-.45]],dtype="f")
def session(path):
    o=ort.SessionOptions();o.inter_op_num_threads=o.intra_op_num_threads=1
    return ort.InferenceSession(str(path),o,providers=["CPUExecutionProvider"])
def infer(model,x):
    inp=model.get_inputs()[0]
    if inp.shape[0]==1 and len(x)>1:return np.concatenate([model.run(None,{inp.name:v[None]})[0] for v in x])
    return model.run(None,{inp.name:x})[0]
def directions(request):
    v=np.abs(request)/np.array([.30,.15,.45],dtype="f")
    axis=v.argmax(1);mag=request[np.arange(len(axis)),axis]
    return np.where(v.max(1)<1e-5,0,1+2*axis+(mag<0).astype(int))
def defaults(files):
    return {"files":{k:str(p) for k,p in files.items()},"modes":{}}
class MotionPolicy:
    def __init__(self,config,models=None):
        self.config=config
        self.models=({k:session(file) for k,file in config["files"].items()} if models is None else models)
    def reset(self,n):
        self.prev_mode=np.full(n,-1,dtype=int);self.heading=np.zeros(n,dtype="d")
        self.request_mode=np.full(n,-1,dtype=int);self.remaining=np.zeros(n,dtype=int)
        self.outgoing=[None]*n
    def targets(self,obs,requested,modes=None):
        req=np.asarray(requested,dtype="f");obs=np.asarray(obs,dtype="f");ids=directions(req)
        if modes is None:modes=[self.config["modes"][DIRECTIONS[i]] for i in ids]
        modes=list(modes)
        for i,direction in enumerate(ids):
            if direction:
                self.remaining[i]=0
                self.outgoing[i]=modes[i]
            elif self.request_mode[i]>0 and self.outgoing[i] is not None:
                self.remaining[i]=int(self.outgoing[i].get("stop_dwell_frames",0))
            if direction==0 and self.remaining[i]>0:
                modes[i]=self.outgoing[i]
                self.remaining[i]-=1
        self.request_mode[:]=ids
        g=obs[:,3:6].astype("d");g/=np.linalg.norm(g,axis=1,keepdims=True).clip(min=1e-6)
        yaw_rate=(-g[:,1]*obs[:,1]-g[:,2]*obs[:,2])/(g[:,1]**2+g[:,2]**2).clip(min=.1)
        self.heading+=yaw_rate*.02;self.heading[ids!=self.prev_mode]=0.
        yaw_error=np.arctan2(-np.sin(self.heading),np.cos(self.heading))
        self.prev_mode[:]=ids
        v=obs.copy();cmd=req.copy()
        for j,mode in enumerate(modes):
            if ids[j]:
                axis=(ids[j]-1)//2
                cmd[j,axis]*=mode.get("scale",1.)
                if axis<2:
                    cmd[j,2]=np.clip(cmd[j,2]+mode.get("heading",2.1)*yaw_error[j]+mode.get("yaw_bias",0.),-.65,.65)
                    cmd[j,1-axis]+=mode.get("cross",0.)
                else:
                    cmd[j,0]+=mode.get("fore_bias",0.)
                    cmd[j,1]+=mode.get("side_bias",0.)
        v[:,48:51]=cmd
        outputs=np.empty((len(v),14),dtype="f")
        for key in dict.fromkeys(mode["expert"] for mode in modes):
            mask=np.array([mode["expert"]==key for mode in modes]);outputs[mask]=infer(self.models[key],v[mask])
        if not np.isfinite(outputs).all():raise ValueError("motion produced a nonfinite target")
        return outputs,cmd

class MotionDriver:
    """Run one robot, retaining the previous raw target and the 0.55 applied-target filter."""
    def __init__(self,directory):
        root=Path(directory)
        cfg=json.loads((root/"motion.json").read_text())
        cfg["files"]={k:str(root/file) for k,file in cfg["files"].items()}
        self.policy=MotionPolicy(cfg)
        self.reset()
    def reset(self,previous=None,filtered=None):
        self.policy.reset(1)
        self.previous=np.zeros((1,14),dtype="f") if previous is None else np.asarray(previous,dtype="f").reshape(1,14).copy()
        self.filtered=self.previous.copy() if filtered is None else np.asarray(filtered,dtype="f").reshape(1,14).copy()
    def step(self,observation,request):
        v=np.asarray(observation,dtype="f").reshape(1,61).copy();v[:,34:48]=self.previous
        self.previous,cmd=self.policy.targets(v,np.asarray(request,dtype="f").reshape(1,3))
        self.filtered=.55*self.previous+.45*self.filtered
        return self.filtered[0].copy()
