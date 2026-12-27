#!/usr/bin/env python3
"""LAN-only visual calibration service; all hardware access is serialized."""
import argparse
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import sys as _network_sys
_network_root = Path(__file__).resolve().parents[1]
if not (_network_root / 'deploy/network_routes.py').is_file(): _network_root = _network_root.parent
_network_sys.path.insert(0, str(_network_root))
from deploy.network_routes import addresses as network_addresses, client_script as navigation_client
import signal
import subprocess
import sys
if sys.version_info < (3,11):raise RuntimeError("标定服务需要 Python 3.11 或以上版本（标准库 tomllib）")
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from calibration_math import *
from hardware import Bus,MockBus,ServoTimeout
import imu_settings
from servo_setup import ServoSetup
from motion import MotionCoordinator,COUNT_DEG
from imu import Reader,configuration,calibration as imu_calibration,set_calibration,body as imu_body,MAX_AGE

ROOT=Path(__file__).resolve().parent
MODEL_SHA=json.loads((ROOT/'static/model/manifest.json').read_text(encoding='utf-8'))['source_sha256']

# robotd builds known to load /etc/robot/visual_calibration.json at startup.
CALIBRATION_READERS={'6cddf3a2b0bcbbc71dc783fb1b0312849d2f69b5bb223090414cac309827f1d2',
                     '99bcb02b2bea293159b94ea0cd7bee971497057cf2b9bd749d7a9592ca6a6eff'}
CALIBRATION_MARKER=b'cannot read visual calibration'
APPLY_UNITS=('xgoduck-calibration.service','robotd.service','xgoduck-web.service','padd.service')
_runtime_cache={}

def runtime_support(path):
    """Check the installed robotd itself; the marker file is static and not trusted."""
    try:
        st=os.stat(path); key=(path,st.st_mtime_ns,st.st_size)
    except OSError as e:
        return {'supported':False,'sha256':None,'reason':'无法读取正式程序：%s'%e,'path':path}
    if key not in _runtime_cache:
        data=Path(path).read_bytes(); sha=hashlib.sha256(data).hexdigest()
        if sha in CALIBRATION_READERS: reason='已知会读取网页标定的版本'
        elif CALIBRATION_MARKER in data: reason='程序包含读取网页标定的代码'
        else: reason=None
        _runtime_cache.clear()
        _runtime_cache[key]={'supported':reason is not None,'sha256':sha,'path':path,
                             'reason':reason or '当前正式程序不读网页标定'}
    return dict(_runtime_cache[key])

def apply_command():
    # The calibration service cannot stop itself and keep going, so a transient unit runs the chain.
    # Restore the current deployment services stopped by calibration.
    chain=' && '.join('systemctl %s %s'%('stop' if i==0 else 'start',u) for i,u in enumerate(APPLY_UNITS))
    return ['systemd-run','--no-block','--collect','--unit=xgoduck-calibration-apply-%d'%time.time(),
            '/bin/sh','-c',chain]

def reference_aligned(profile):
    mark=profile.get('reference_pose',{})
    return isinstance(mark,dict) and mark.get('model_sha256')==MODEL_SHA and mark.get('angles')==HOME

def atomic_save(path,data):
    path=Path(path); path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        backup=path.parent/'calibration-backups'
        backup.mkdir(exist_ok=True)
        dest=backup/(path.name+'.'+str(time.time_ns())+'.json')
        dest.write_bytes(path.read_bytes())
    temp=path.with_name(path.name+'.tmp')
    with temp.open('w',encoding='utf-8') as f:
        json.dump(data,f,ensure_ascii=False,indent=2,allow_nan=False); f.flush(); os.fsync(f.fileno())
    os.replace(temp,path)

class App:
    def __init__(self,args):
        self.init_state(args)
        self.bus=MockBus(self.profile) if args.mock else Bus(args.port,
            speed_restore_path='/etc/robot/calibration_speed_restore.json', position_limits=self.saved['lim'])
        if args.mock and getattr(args,'mock_servo_id',None) is not None:
            self.bus.pos={args.mock_servo_id:2048};self.bus.on={args.mock_servo_id:False}
        self.id_setup=ServoSetup(self.bus,None if args.mock else getattr(args,'id_journal','/var/lib/easyduck/servo-id-changes.jsonl'))
        self.motion=MotionCoordinator(self.bus)
        if not args.mock and self.imu_config['source']=='i2c':
            self.reader=Reader(self.imu_config,imu_calibration(self.profile,self.imu_config['model']));self.reader.start()
        elif not args.mock:self.imu_status['error']='标定台需要 source=i2c；当前配置为 bus'
        self.thread=threading.Thread(target=self.poll,daemon=True); self.thread.start()

    def studio_profile(self, profile):
        return profile

    def file_profile(self, profile):
        return profile

    def home_review_ids(self):
        mark = self.saved.get('reference_pose')
        if not isinstance(mark, dict) or mark.get('model_sha256') != MODEL_SHA or 'angles' in mark:
            return []
        ids = mark.get('pending_ids')
        if not isinstance(ids, list) or any(type(sid) is not int or sid not in IDS for sid in ids):
            return []
        return sorted(set(ids))

    def prepare_reference(self, saved, draft=None):
        pending = self.home_review_ids()
        if not pending and not reference_aligned(self.saved):
            if draft is not None:
                saved.pop('reference_pose', None)
                draft.pop('reference_pose', None)
            return
        original = self.saved.get('reference_pose')
        if draft is None and not pending and reference_aligned(saved) and saved['reference_pose'] != original:
            return
        edited = [sid for sid in IDS if any(saved[key][str(sid)] != self.saved[key][str(sid)]
                                            for key in ('zero', 'sign'))]
        if pending or edited:
            mark = dict(model_sha256=MODEL_SHA, pending_ids=sorted(set(pending + edited)))
            saved['reference_pose'] = mark
            if draft is not None:
                draft['reference_pose'] = copy.deepcopy(mark)
        elif not reference_aligned(saved):
            saved['reference_pose'] = copy.deepcopy(original)

    def confirm_saved_home(self, request):
        if request.get('confirmed') is not True or request.get('revision') != self.revision:
            raise ValueError('请刷新后重新确认已保存的 HOME')
        if self.profile != self.saved or self.motion.job:
            raise ValueError('请先停止运动并保存或撤销草稿')
        if not self.home_review_ids() or not Path(self.args.profile).is_file():
            raise ValueError('没有待确认的微调，请先记录整机参考站姿')
        for sid in IDS:
            if self.bus.read_raw(sid, 40, 1) != b'\0':
                raise ValueError('请先确认全部舵机断力')
        saved = dict(self.saved, reference_pose=dict(model_sha256=MODEL_SHA, angles=list(HOME)))
        validate_profile(saved)
        atomic_save(self.args.profile, self.file_profile(saved))
        self.saved = saved
        self.profile = copy.deepcopy(saved)
        self.revision += 1
        return {'message': '已确认保存的 15 个 HOME，未改动关节和 IMU 数值'}

    def init_state(self,args):
        """Load the editable profile without taking ownership of any hardware."""
        self.args=args; self.lock=threading.RLock(); self.stop=threading.Event(); self.leaving=False
        baseline=json.loads(Path(args.baseline).read_text(encoding='utf-8'))
        baseline.setdefault('imu',{'model':'lsm6dsv16x','frame':'sensor-v1','mount':[1,0,0,0],'gyro_bias':[0,0,0],'mount_valid':False})
        self.saved=json.loads(Path(args.profile).read_text()) if Path(args.profile).exists() else baseline
        self.saved=self.studio_profile(self.saved)
        validate_profile(self.saved)
        self.profile=copy.deepcopy(self.saved); self.revision=0
        self.rows={}; self.servo_retry_at={}; self.imu=None; self.samples={}; self.history=[]; self.hz=0
        self.imu_config=({'source':'i2c','model':'lsm6dsv16x','i2c_dev':'/dev/i2c-3','i2c_addr':107,
                          'fusion':'sflp','lever_arm':[0,0,0],'g_filter_k':.05,'accel_trust_g':.3} if args.mock
                         else configuration(getattr(args,'config','/etc/robot/robotd.toml')))
        self.imu_status={'model':self.imu_config['model'],'connected':False,'capabilities':{},'error':'initializing'}
        self.imu_key=None
        self.reader=None

    def poll_ids(self, now):
        # Reserve one probe per round for absent or newly attached servos.
        ready = [sid for sid in IDS if sid in self.rows and sid not in self.servo_retry_at]
        probes = [sid for sid in IDS if sid not in ready and self.servo_retry_at.get(sid,0)<=now]
        if probes:
            ready.append(min(probes,key=lambda sid:self.servo_retry_at.get(sid,0)))
        return ready

    def read_row(self,sid):
        try:
            b=self.bus.read(sid,56,15)
            p=int.from_bytes(b[:2],'little')
            if not 0<=p<=4095: raise IOError('位置超出单圈范围')
            torque=self.bus.read(sid,40,1)[0]
            if torque not in (0,1): raise IOError('力矩寄存器不是0/1')
            raw=int.from_bytes(b[13:15],'little')
            current=-(raw&32767) if raw&32768 else raw
            raw_position=getattr(self.bus,'raw_positions',{}).get(sid,p)
            self.rows[sid]={'count':p,'position_raw':raw_position,'position_signed':Bus.signed_position(raw_position),
                'torque':bool(torque),'voltage':b[6]/10,'temperature':b[7],
                'current_raw':current,'current_ma':current*6.5,'at':time.monotonic(),'error':None}
            self.servo_retry_at.pop(sid,None)
        except Exception as e:
            now=time.monotonic()
            if isinstance(e,ServoTimeout):
                self.servo_retry_at[sid]=now+1
            else:
                self.servo_retry_at.pop(sid,None)
            self.rows[sid]={'count':None,'torque':None,'at':now,'error':str(e)}

    def update_imu(self):
        self.reader.set_calibration(imu_calibration(self.profile,self.imu_config['model']))
        snap=self.reader.snapshot();sample=snap.pop('sample');now=time.monotonic()
        self.imu_status={'model':self.imu_config['model'],**snap,
            'ages_ms':{k:round((now-v[1])*1000) for k,v in sample.items()}}
        if not snap['error'] and all(k in sample and 0<=now-sample[k][1]<=MAX_AGE for k in ('quat','gyro')):
            q,w=sample['quat'],sample['gyro'];key=(q[1],w[1])
            self.imu={'quat':list(q[0]),'gyro':list(w[0]),'acc':list(sample['accel'][0]) if 'accel' in sample else None,
                      'at':min(q[1],w[1]),'quat_at':q[1],'gyro_at':w[1]}
            self.imu_key=key
        else:self.imu=None
        self.history=self.reader.history_snapshot()

    def poll(self):
        while not self.stop.is_set():
            start=time.monotonic()
            with self.lock:
                id_mode=self.id_setup.active
                if id_mode:self.id_setup.tick()
                job=self.motion.job if not id_mode else None
                ids=(job.get('ids') or [job['id']]) if job else self.poll_ids(start)
            if id_mode:
                self.stop.wait(.005)
                continue
            for sid in ids:
                with self.lock:
                    if self.id_setup.active or self.stop.is_set():break
                    # During motion, service only its members; slow unrelated
                    # servos must not delay the selected joint's trajectory.
                    if job and not self.motion.owns(sid):continue
                    self.read_row(sid)
                    if self.motion.owns(sid):self.motion.tick(self.rows,only=sid)
                # Yield between transactions, even when a round overruns.
                self.stop.wait(.001)
            with self.lock:
                if self.reader:self.update_imu()
                elif self.args.mock:
                    self.imu={'quat':list(DEFAULT_MOUNT),'gyro':[0,0,0],'acc':[1,0,0],'at':time.monotonic()}
                    self.history.append(copy.deepcopy(self.imu));self.history=self.history[-160:]
                    self.imu_status={'model':self.imu_config['model'],'connected':True,'capabilities':{'orientation':True,'gyro':True,'accel':True},'error':None,'ages_ms':{'quat':0,'gyro':0,'accel':0}}
            elapsed=time.monotonic()-start
            self.hz=1/max(.06,elapsed)
            self.stop.wait(max(.001,.06-elapsed))

    def state(self):
        with self.lock:
            if self.reader:self.update_imu()
            now=time.monotonic(); rows=[]; aligned=reference_aligned(self.profile)
            for i,sid in enumerate(IDS):
                k=str(sid); r=copy.deepcopy(self.rows.get(sid,{})); age=now-r.pop('at',0)
                if age>.4 and r.get('count') is not None: r.update(count=None,torque=None,error='反馈已过期')
                r.update(id=sid,name=NAMES[i],label=LABELS[i],age_ms=round(age*1000),
                         angle=None if r.get('count') is None else angle(HOME[i],r['count'],self.profile['zero'][k],self.profile['sign'][k]))
                rows.append(r)
            imu=None;cfg=imu_calibration(self.profile,self.imu_config['model'])
            if self.imu and now-self.imu['at']<=MAX_AGE:
                imu=copy.deepcopy(self.imu)
                sample={k:(imu[key],imu.get(k+'_at',imu['at'])) for k,key in (('quat','quat'),('gyro','gyro'))}
                transformed=imu_body(sample,cfg,now)
                if transformed:imu.update(transformed)
                imu['age_ms']=round((now-imu.pop('at'))*1000)
            status=copy.deepcopy(self.imu_status);status['calibration_valid']=cfg.get('mount_valid',True)
            if self.reader:
                snap=self.reader.snapshot();status.update(connected=snap['connected'],error=snap['error'],capabilities=snap['capabilities'])
                status['ages_ms']={k:round((now-v[1])*1000) for k,v in snap['sample'].items()}
            status['fresh']=imu is not None;status['fusion']=self.imu_config['fusion']
            status['valid']={k:age is not None and 0<=age<=MAX_AGE*1000 for k,age in ((k,status.get('ages_ms',{}).get(k)) for k in ('quat','gyro','accel'))}
            if self.reader:status['valid']={k:k in snap['sample'] and 0<=now-snap['sample'][k][1]<=MAX_AGE for k in ('quat','gyro','accel')}
            return {'rows':rows,'imu':imu,'imu_status':status,'profile':copy.deepcopy(self.profile),'revision':self.revision,'hz':round(self.hz,1),
                    'imu_config':{k:self.imu_config[k] for k in imu_settings.KEYS},
                    'imu_devices':sorted(set([self.imu_config['i2c_dev']]+[str(p) for p in Path('/dev').glob('i2c-*')])),
                    'mock':self.args.mock,'poses':copy.deepcopy(self.samples),'dirty':self.profile!=self.saved,
                    'runtime_support':runtime_support(self.args.robotd),
                    'profile_path':self.args.profile,'home':dict(zip(NAMES,HOME)),
                    'reference_aligned':aligned,'home_review_ids':self.home_review_ids(),
                    'profile_saved':Path(self.args.profile).is_file(),
                    'motion':copy.deepcopy(self.motion.status),'id_setup':self.id_setup.state()}

    def command(self,d,*,editor=None):
        with self.lock:
            if not isinstance(d,dict): raise ValueError('请求必须是对象')
            op=d.get('op')
            if op=='cancel_exit':
                self.leaving=False; return {'message':'已取消页面切换'}
            if self.leaving: raise ValueError('正在退出标定，请等待页面切换完成')
            if op in ('imu_configure','imu_detect'):
                if 'revision' in d and d['revision']!=self.revision:raise ValueError('状态已更新，请刷新后重新选择IMU')
                if self.motion.job:raise ValueError('请先停止实物运动，再切换IMU')
                if self.id_setup.active:raise ValueError('请先退出舵机ID分配')
                if self.profile!=self.saved:raise ValueError('请先保存或撤销已有标定草稿')
                old=self.imu_config;old_reader=self.reader
                if old_reader:old_reader.stop()
                try:
                    if op=='imu_detect':
                        selection=({k:self.imu_config[k] for k in ('model','i2c_dev','i2c_addr','fusion')} if self.args.mock else imu_settings.detect(self.imu_config['i2c_dev']))
                    else:selection=d.get('config')
                    if self.args.mock:cfg=imu_settings.selected(self.imu_config,selection)
                    else:
                        original,updated,cfg=imu_settings.prepare(self.args.config,selection)
                        if original!=updated.encode('utf-8'):imu_settings.commit(self.args.config,original,updated)
                except Exception:
                    if old_reader:
                        self.reader=Reader(old,imu_calibration(self.profile,old['model']));self.reader.start()
                    raise
                self.imu_config=cfg;self.reader=None;self.imu=None;self.samples={};self.history=[];self.imu_key=None
                self.imu_status={'model':cfg['model'],'connected':False,'capabilities':{},'error':'正在连接 IMU'}
                if not self.args.mock:
                    self.reader=Reader(cfg,imu_calibration(self.profile,cfg['model']));self.reader.start()
                self.revision+=1
                return {'message':('模拟检查完成，未访问实物。' if self.args.mock else '已识别 '+cfg['model'].upper()+'，正在连接。'),'persisted':not self.args.mock}
            if op=='id_enter':
                if self.motion.job: raise ValueError('请先停止实物运动')
                if self.profile!=self.saved: raise ValueError('请先保存或撤销标定草稿')
                self.id_setup.active=True
                return {'message':'已进入 ID 分配模式；暂停标定采样和运动，已编号舵机可保留连接，每次只新增一只待编号舵机'}
            if op=='id_exit':
                self.id_setup.require_idle()
                for sid in set(self.id_setup.found) | self.id_setup.held_ids:
                    if self.bus.read_raw(sid,40,1)!=b'\0': raise ValueError('请先确认发现的舵机全部断力')
                self.id_setup.active=False;self.rows.clear();self.servo_retry_at.clear()
                return {'message':'已退出 ID 设置，恢复读取现有关节；已有 ID 和标定保持不变。'}
            if op=='id_scan':
                self.id_setup.scan();return {'message':'正在扫描 ID 0～253，不修改舵机参数'}
            if op=='id_stop':
                self.id_setup.scanning=False;return {'message':'已停止扫描，保留已发现的 ID'}
            if op=='id_hold':
                result=self.id_setup.hold(d.get('id'))
                return {'message':'ID %s 已上力保持当前位置；请轻轻试扭确认，勿强行拧动。确认后先松力矩，再写入 ID'%result['id'],'servo':result}
            if op=='off_all' and self.id_setup.active:
                self.id_setup.scanning=False
                failures={}
                order=sorted(set(self.id_setup.found) | self.id_setup.held_ids)
                for sid in order:
                    try: self.id_setup.relax(sid)
                    except Exception as error: failures[sid]=str(error)
                if failures: raise IOError('部分未确认断力：'+str(failures))
                return {'message':'已发现的舵机均已回读确认松力矩'}
            if op in ('id_select','id_relax'):
                result=(self.id_setup.select if op=='id_select' else self.id_setup.relax)(d.get('id'))
                return {'message':'ID %s 已%s'%(result['id'],'确认断力' if not result['torque'] else '读取，当前仍上力'),'servo':result}
            if op=='id_change':
                return self.id_setup.change(d.get('id'),d.get('new_id'),d.get('single_confirmed'))
            if self.id_setup.active: raise ValueError('ID 分配模式下禁止运动和标定保存，请先返回姿态标定')
            if op == 'confirm_saved_home':
                return self.confirm_saved_home(d)
            if op=='stop_motion':
                return self.motion.cancel()
            if op=='off_all':
                self.motion.cancel('已取消运动并松力矩',release=True)
                failures={}
                for sid in IDS:
                    try: self.bus.torque(sid,False)
                    except Exception as e: failures[sid]=str(e)
                if failures: raise IOError('部分未确认断力：'+json.dumps(failures,ensure_ascii=False))
                return {'message':'15个舵机已回读确认松力矩'}
            if op=='on_all':
                if self.motion.job: raise ValueError('请先停止运动，再全部上力')
                try:
                    for sid in IDS:
                        actual=self.bus.read(sid,40,1)[0]
                        if actual not in (0,1): raise IOError('ID%s 力矩状态未知'%sid)
                        if actual==0:self.bus.torque(sid,True)
                        else:
                            current=int.from_bytes(self.bus.read(sid,56,2),'little')
                            if not 0<=current<=4095:raise IOError('ID%s 位置读数无效'%sid)
                            self.bus.goal(sid,current)
                    for sid in IDS:
                        if self.bus.read(sid,40,1)[0]!=1:raise IOError('ID%s 未回读确认上力'%sid)
                except Exception as e:
                    failures=[]
                    for sid in IDS:
                        try:self.bus.torque(sid,False)
                        except Exception:failures.append(sid)
                    raise IOError('全部上力失败，已逐个尝试断力：%s；断力未确认：%s'%(e,failures)) from e
                return {'message':'15个舵机已上力并保持各自当前位置，已逐个回读确认'}
            if op=='home_one':
                sid=d.get('id')
                if type(sid) is not int or sid not in IDS:raise ValueError('无效舵机ID')
                if d.get('revision')!=self.revision:raise ValueError('草稿已变化，请刷新后重试')
                key=str(sid)
                if any(self.profile[field][key]!=self.saved[field][key] for field in ('zero','sign','lim')) or ((sid in self.profile.get('limits_pending',[]))!=(sid in self.saved.get('limits_pending',[]))):
                    raise ValueError('请先保存当前关节或撤销该关节的修改，再回已保存 HOME')
                target=self.saved['zero'][key]
                lo,hi=self.saved['lim'][key]
                if not 0<=target<=4095 or not lo<=target<=hi:raise ValueError('已保存 HOME 超出当前关节活动范围，请先核对标定')
                return self.motion.start(sid,[target],d.get('speed',5),'home',['ID%s 正在缓慢回已保存 HOME'%sid])
            if op=='home':
                if d.get('revision')!=self.revision:raise ValueError('草稿已变化，请刷新后重试')
                if self.profile!=self.saved:raise ValueError('请先保存标定或撤销草稿，再回已保存的HOME')
                targets={sid:self.profile['zero'][str(sid)] for sid in IDS}
                return self.motion.start_home(targets,d.get('speed',5))
            if op=='torque':
                sid=d['id']
                if type(sid) is not int or sid not in IDS or type(d['on']) is not bool: raise ValueError('无效力矩请求')
                if not d['on'] and self.motion.owns(sid):
                    self.motion.cancel('已取消运动并松力矩',release=True)
                actual=self.bus.read(sid,40,1)[0]
                if actual not in (0,1): raise IOError('实际力矩状态未知')
                if d['on'] and actual!=0: raise IOError('状态已改变，请刷新后重试')
                try: state=self.bus.torque(sid,d['on'])
                except Exception:
                    if d['on']:
                        try: self.bus.torque(sid,False)
                        except Exception: pass
                    self.rows[sid]={'count':None,'torque':None,'at':time.monotonic(),'error':'力矩操作失败，需要重新回读'}
                    raise
                self.rows.pop(sid,None)
                return {'message':'ID%s 已%s力矩并回读确认'%(sid,'上' if state else '松'),'torque':state}
            if op in ('step','test_limits'):
                sid=d['id']
                if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
                if d.get('revision')!=self.revision: raise ValueError('标定草稿已变化，请刷新后重试')
                lo,hi=self.profile['lim'][str(sid)]
                if op=='step':
                    degrees=d['degrees']
                    if type(degrees) not in (int,float) or not math.isfinite(degrees) or not .1<=abs(degrees)<=45:
                        raise ValueError('步长需在0.1～45度之间')
                    current=int.from_bytes(self.bus.read(sid,56,2),'little')
                    if not 0<=current<=4095: raise IOError('当前位置无效')
                    target=current+round(self.profile['sign'][str(sid)]*degrees/COUNT_DEG)
                    # If already outside the saved window, allow only recovery toward it.
                    if current<lo:
                        if target<=current: raise ValueError('已低于下限，只允许朝范围内移动')
                        target=min(target,hi)
                    elif current>hi:
                        if target>=current: raise ValueError('已高于上限，只允许朝范围内移动')
                        target=max(target,lo)
                    else:target=min(hi,max(lo,target))
                    if target==current:
                        if sid in self.profile.get('limits_pending',[]): raise ValueError('已到编码器单圈边界，不能继续此方向；这不是机械限位，不能按整圈绕回')
                        raise ValueError('已到所设限位，不能继续此方向')
                    targets=[target];labels=['正在步进，完成后保持'];kind='step'
                else:
                    if sid in self.profile.get('limits_pending',[]): raise ValueError('该关节尚未确认机械限位，不能自动测试；请先手动设置上下限并确认')
                    targets=[hi,lo,round((lo+hi)/2)]
                    labels=['正在缓慢前往计数上限','正在缓慢前往计数下限','正在回到上下限中间'];kind='limits'
                result=self.motion.start(sid,targets,d.get('speed',5),kind,labels)
                result['message']='ID%s %s'%(sid,result['message'])
                return result
            # Servo release, stop and supervision stay available even when
            # the editor has not been loaded or the storage is unavailable.
            if editor is None:
                from k230d_editor import command as editor
            result = editor(self, d, op, MODEL_SHA, apply_command, atomic_save, runtime_support)
            if op in ('save', 'save_one') and self.home_review_ids():
                result['message'] += '。请到整机检查确认已保存的 HOME'
            return result

    def close(self):
        self.stop.set(); self.thread.join(timeout=3)
        with self.lock:
            self.motion.cancel('服务退出，已取消运动',release=True)
            for sid in set(IDS) | set(self.id_setup.found) | self.id_setup.held_ids | set(getattr(self.bus,'original_speeds',{})):
                try: self.bus.torque(sid,False)
                except Exception as e: print('shutdown torque-off:',sid,str(e),flush=True)
            failures=self.bus.restore_speeds()
            self.bus.close()
            if self.reader: self.reader.stop()
            if failures:raise IOError('标定退出时速度恢复未确认：'+str(failures))

class Handler(SimpleHTTPRequestHandler):
    def __init__(self,*args,**kw): super().__init__(*args,directory=str(ROOT/'static'),**kw)
    def log_message(self,fmt,*args): pass
    def end_headers(self):
        self.send_header('Cache-Control','no-store'); self.send_header('X-Content-Type-Options','nosniff')
        super().end_headers()
    def reply(self,data,status=200):
        b=json.dumps(data,ensure_ascii=False,allow_nan=False).encode()
        self.send_response(status); self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        path=urlsplit(self.path).path
        if path=='/api/network-addresses': self.reply(network_addresses())
        elif path=='/navigation-client.js':
            data=navigation_client()
            self.send_response(200); self.send_header('Content-Type','text/javascript; charset=utf-8')
            self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
        elif path=='/api/state': self.reply(self.server.app.state())
        elif path in ('/','/index.html'):
            data=(ROOT/'static/index.html').read_bytes().replace(b'__SETUP_PORT__',str(int(os.environ.get('EASYDUCK_SETUP_PORT','80'))).encode())
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
        else: super().do_GET()
    def do_POST(self):
        if self.path!='/api/command': self.reply({'error':'不存在'},404); return
        # JSON + same-origin only: avoid a foreign webpage issuing robot commands.
        origin=self.headers.get('Origin')
        if (origin and origin!='http://'+self.headers.get('Host','')) or not self.headers.get('Content-Type','').startswith('application/json'):
            self.reply({'error':'请求来源不匹配'},403); return
        try:
            n=int(self.headers.get('Content-Length','0'))
            if not 0<n<32768: raise ValueError('请求大小无效')
            self.reply(self.server.app.command(json.loads(self.rfile.read(n))))
        except (ValueError,KeyError,TypeError,IOError) as e: self.reply({'error':str(e)},400)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--port',default='/dev/ttyS1'); p.add_argument('--http-port',type=int,default=8766)
    p.add_argument('--bind',default='0.0.0.0'); p.add_argument('--baseline',default='/etc/robot/zero_pos.json')
    p.add_argument('--config',default='/etc/robot/robotd.toml',help='same hardware configuration as robotd')
    p.add_argument('--profile',default='/etc/robot/visual_calibration.json')
    p.add_argument('--runtime-marker',default='/etc/robot/visual-calibration-runtime-v1'); p.add_argument('--mock',action='store_true')
    p.add_argument('--mock-servo-id',type=int,choices=range(254),help='single-servo offline preview (requires --mock)')
    p.add_argument('--id-journal',default='/var/lib/easyduck/servo-id-changes.jsonl')
    p.add_argument('--robotd',default='/opt/robot/daemon/bin/robotd')
    p.add_argument('--dry-run-apply',action='store_true',help='print the apply/exit systemd command instead of running it')
    args=p.parse_args();
    if args.mock_servo_id is not None and not args.mock:p.error('--mock-servo-id requires --mock')
    app=App(args); server=ThreadingHTTPServer((args.bind,args.http_port),Handler); server.app=app
    def stop(*_): threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    print('calibration listening',args.http_port,'mock=',args.mock,flush=True)
    try: server.serve_forever()
    finally: server.server_close(); app.close()
if __name__=='__main__': main()
