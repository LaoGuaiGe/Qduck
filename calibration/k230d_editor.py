"""Calibration edits. The caller holds the existing application lock."""
import copy
import json
import math
from pathlib import Path
import subprocess
import time

from calibration_math import HOME, IDS, POSES, dot, gravity, norm, solve_mount, validate_profile
from imu import MAX_AGE, set_calibration, calibration as imu_calibration


def command(self, d, op, MODEL_SHA, apply_command, atomic_save, runtime_support):
    if op=='prepare_joint':
        sid=d.get('id')
        request={'id':sid,'revision':d.get('revision'),'confirmed':d.get('confirmed')}
        turns=self.command({'op':'reset_turns',**request})
        try:
            self.command({'op':'reset_limits_one',**request})
        except Exception as error:
            raise IOError('圈数已清除，但旧范围未确认清除，请核对状态；未设置硬件中位：%s'%error) from error
        return {'message':'ID%s 已清圈并清除旧范围；保持断力。HOME、方向及硬件中位未改，其他关节不受影响'%sid,'turns':turns['result']}
    if op=='reset_turns':
        if self.motion.job: raise ValueError('请先停止运动，再清除圈数')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新后重试')
        sid=d.get('id')
        if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
        if d.get('confirmed') is not True: raise ValueError('请确认仅清除当前关节累计圈数，不设置硬件中位')
        if self.bus.read_raw(sid,40,1)!=b'\0': raise ValueError('请先松开此关节的力矩，再清除圈数')
        result=self.bus.reset_position_turns(sid)
        self.read_row(sid)
        return {'message':'ID%s 累计位置 %s → %s；%s，保持断力，HOME、方向、范围和硬件中位均未修改'%(sid,result['before'],result['after'],'圈数已清除' if result['changed'] else '无需清圈'),'result':result}
    if op=='center_servo':
        if self.motion.job: raise ValueError('请先停止运动，再设置硬件中位')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新后重试')
        sid=d.get('id')
        if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
        if d.get('confirmed') is not True: raise ValueError('请确认已将关节摆到正确的安装中位；此操作改变舵机永久中位')
        if sid not in self.profile.get('limits_pending',[]): raise ValueError('此关节已有已确认限位；请先按新机器人流程清除旧限位')
        before=self.bus.center_snapshot(sid)
        record={'id':sid,'before':before,'saved_profile':copy.deepcopy(self.saved),'draft_profile':copy.deepcopy(self.profile)}
        journal=Path(self.args.profile).parent/'calibration-backups'/('servo-center-%s-%s.json'%(sid,time.time_ns()))
        atomic_save(journal,record)
        try:
            result=self.bus.set_center(sid,before)
        except Exception as e:
            record['error']=str(e);atomic_save(journal,record)
            raise
        record['result']=result;atomic_save(journal,record)
        saved=copy.deepcopy(self.saved);draft=copy.deepcopy(self.profile)
        for profile in (saved,draft):
            profile['lim'][str(sid)]=[0,4095]
            profile['limits_pending']=list(dict.fromkeys(profile.get('limits_pending',[])+[sid]))
            profile.pop('reference_pose',None)
            validate_profile(profile)
        atomic_save(self.args.profile,self.file_profile(saved))
        self.saved=saved;self.profile=draft;self.revision+=1
        return {'message':'ID%s 硬件中位已回读确认：%s，保持断力；HOME 尚未更新，请单独记录当前位置为 HOME，再确认范围与方向。未修改其他舵机、P/D或限流'%(sid,result['position']),'result':result}
    if op=='reset_limits_one':
        if self.motion.job: raise ValueError('请先停止运动，再清除当前关节旧限位')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新后重试')
        sid=d.get('id')
        if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
        if d.get('confirmed') is not True: raise ValueError('请确认仅清除当前关节的旧限位')
        saved=copy.deepcopy(self.saved);draft=copy.deepcopy(self.profile)
        for profile in (saved,draft):
            profile['lim'][str(sid)]=[0,4095]
            profile['limits_pending']=[i for i in IDS if i==sid or i in profile.get('limits_pending',[])]
            validate_profile(profile)
        atomic_save(self.args.profile,self.file_profile(saved))
        self.saved=saved;self.profile=draft;self.revision+=1
        return {'message':'ID%s 旧范围已单独清除并备份；其他关节、HOME、方向和IMU均未修改。请为此关节重新确认机械范围'%sid}
    if op=='reset_limits':
        if type(d.get('id')) is not int or d['id'] not in IDS:
            raise ValueError('已停用不指定关节的全局范围清除，请刷新页面，只清理当前关节')
        return self.command({**d,'op':'reset_limits_one'})
    if op=='confirm_limits':
        if self.motion.job: raise ValueError('请先停止运动，再确认限位')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新后重试')
        sid=d.get('id')
        if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
        validate_profile(self.profile)
        self.profile['limits_pending']=[i for i in self.profile.get('limits_pending',[]) if i!=sid]
        self.revision+=1
        return {'message':'ID%s 当前限位已确认到草稿，请保存标定后使用'%sid}
    if op=='capture_home_one':
        if self.motion.job: raise ValueError('请先停止运动，再记录HOME')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新后重试')
        sid=d.get('id')
        if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
        p=int.from_bytes(self.bus.read(sid,56,2),'little')
        lo,hi=self.profile['lim'][str(sid)]
        if not 0<=p<=4095 or not lo<=p<=hi: raise ValueError('当前位置超出当前范围，请先核对该关节限位')
        profile=copy.deepcopy(self.profile);profile['zero'][str(sid)]=p
        validate_profile(profile)
        self.profile=profile;self.revision+=1
        return {'message':'ID%s 的当前位置 %s 已记为HOME草稿；点击保存标定后生效，舵机不动作'%(sid,p),'position':p}
    if op=='capture_home_all':
        if self.motion.job: raise ValueError('请先停止运动，再记录全部HOME')
        if d.get('revision')!=self.revision: raise ValueError('标定已变化，请刷新后重试')
        if self.profile!=self.saved: raise ValueError('请先保存或撤销已有草稿，再记录全部HOME')
        captured={}
        for sid in IDS:
            p=int.from_bytes(self.bus.read(sid,56,2),'little')
            lo,hi=self.saved['lim'][str(sid)]
            if not 0<=p<=4095: raise IOError('ID%s 当前位置无效，未保存任何HOME'%sid)
            if not lo<=p<=hi: raise ValueError('ID%s 当前位置超出所设上下限，未保存任何HOME'%sid)
            captured[str(sid)]=p
        saved=copy.deepcopy(self.saved)
        saved['zero']=captured
        saved['reference_pose']={'model_sha256':MODEL_SHA,'angles':list(HOME)}
        saved['saved_at']=time.strftime('%Y-%m-%d %H:%M:%S')
        validate_profile(saved)
        atomic_save(self.args.profile,self.file_profile(saved))
        self.saved=saved;self.profile=copy.deepcopy(saved);self.revision+=1
        return {'message':'15个当前位置已保存为HOME，已启用实时对比；舵机未执行运动'}
    if op=='preview':
        if self.motion.job: raise ValueError('请先停止实物运动，再修改标定')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新页面重试')
        self.profile=copy.deepcopy(validate_profile(self.studio_profile(d['profile']))); self.revision+=1
        return {'message':'编辑已更新到草稿；尚未保存'}
    if op=='discard':
        if self.motion.job: raise ValueError('请先停止实物运动，再撤销草稿')
        self.profile=copy.deepcopy(self.saved); self.revision+=1; self.samples={}
        return {'message':'已恢复已保存参数'}
    if op=='save_one':
        if self.motion.job: raise ValueError('请先停止实物运动，再保存')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新页面重试')
        sid=d.get('id')
        if type(sid) is not int or sid not in IDS: raise ValueError('无效舵机ID')
        key=str(sid);saved=copy.deepcopy(self.saved);draft=copy.deepcopy(self.profile)
        changed_pose=any(saved[field][key]!=draft[field][key] for field in ('zero','sign'))
        for field in ('zero','sign','lim'):saved[field][key]=copy.deepcopy(draft[field][key])
        if 'limits_pending' in saved or 'limits_pending' in draft:
            pending=set(saved.get('limits_pending',[]))
            if sid in draft.get('limits_pending',[]):pending.add(sid)
            else:pending.discard(sid)
            saved['limits_pending']=[i for i in IDS if i in pending]
        if changed_pose:
            self.prepare_reference(saved,draft)
        saved['saved_at']=time.strftime('%Y-%m-%d %H:%M:%S');draft['saved_at']=saved['saved_at']
        validate_profile(saved);validate_profile(draft)
        atomic_save(self.args.profile,self.file_profile(saved))
        self.saved=saved;self.profile=draft;self.revision+=1
        return {'message':'ID%s 的HOME、方向和活动范围已保存并备份；其他关节和IMU草稿未保存，力矩状态不变'%sid}
    if op=='save':
        if self.motion.job: raise ValueError('请先停止实物运动，再保存')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新页面重试')
        validate_profile(self.profile)
        saved=copy.deepcopy(self.profile); saved['saved_at']=time.strftime('%Y-%m-%d %H:%M:%S')
        self.prepare_reference(saved)
        atomic_save(self.args.profile,self.file_profile(saved)); self.saved=saved; self.profile=copy.deepcopy(saved); self.revision+=1
        runtime=runtime_support(self.args.robotd)
        if runtime['supported']:
            return {'message':'标定已保存并留备份；正式程序（robotd %s）启动时读取，点“退出标定并应用到正式控制”后生效'%runtime['sha256'][:8]}
        return {'message':'已保存，但当前正式程序（robotd %s）不读网页标定，保存不会影响网页控制'%(runtime['sha256'] or '未知')[:8],'warning':True}
    if op in ('apply_exit','prepare_exit'):
        if d.get('confirm') is not True: raise ValueError('需要确认机器人已躺好或扶住')
        if self.motion.job: raise ValueError('请先停止实物运动，再退出标定')
        if d.get('revision')!=self.revision: raise ValueError('草稿已变化，请刷新页面重试')
        if self.profile!=self.saved: raise ValueError('有未保存草稿：请先保存或撤销，再退出标定')
        if self.home_review_ids(): raise ValueError('请先在整机检查中确认已保存的 HOME')
        for sid in IDS:
            if self.bus.read(sid,40,1)[0]!=0: raise ValueError('退出前请先全部松力矩')
        if op=='prepare_exit':
            self.leaving=True
            return {'message':'草稿、运动和力矩已核对，准备退出标定'}
        runtime=runtime_support(self.args.robotd)
        cmd=apply_command()
        if self.args.mock or self.args.dry_run_apply:
            print('apply_exit dry-run:',json.dumps(cmd,ensure_ascii=False),flush=True)
            return {'message':'离线演示：未执行，将运行 '+' '.join(cmd),'command':cmd,'runtime_support':runtime}
        r=subprocess.run(cmd,capture_output=True,text=True,timeout=5)
        if r.returncode: raise IOError('退出标定命令提交失败：'+(r.stderr or r.stdout).strip()[-300:])
        return {'message':'已提交：停止标定 → 启动robotd → 启动网页控制。robotd启动后为xgo_off，不会上力；本页随后断开，请改用网页控制（9527）。'+
                ('' if runtime['supported'] else '注意：当前robotd不读网页标定。'),'command':cmd,'runtime_support':runtime,
                'warning':not runtime['supported']}
    if op in ('pose','bias'):
        if self.reader:self.update_imu()
        if self.motion.job: raise ValueError('请先停止实物运动，再采集IMU')
        if not self.imu or time.monotonic()-self.imu['at']>MAX_AGE: raise ValueError('IMU没有新鲜反馈，不能采集')
        h=[v for v in self.history if time.monotonic()-v['at']<2]
        if len(h)<20 or h[-1]['at']-h[0]['at']<1: raise ValueError('请保持静止至少2秒再采集')
        avg=[sum(v['gyro'][i] for v in h)/len(h) for i in range(3)]
        spread=max(math.sqrt(sum((v['gyro'][i]-avg[i])**2 for v in h)/len(h)) for i in range(3))
        if spread>.025 or max(abs(x) for x in avg)>.15: raise ValueError('机器人仍在移动，请保持静止')
        gs=[gravity(v['quat']) for v in h]; g=norm([sum(v[i] for v in gs) for i in range(3)])
        if max(math.acos(max(-1,min(1,dot(g,v)))) for v in gs)>.04: raise ValueError('姿态未保持稳定，请静止2秒')
        if op=='bias':
            set_calibration(self.profile,self.imu_config['model'],gyro_bias=avg); self.revision+=1
            return {'message':'静止偏置已采集到草稿，请检查后保存','bias':avg}
        name=d['pose']
        if name not in POSES: raise ValueError('未知姿态')
        self.samples[name]=g
        return {'message':'姿态采集完成','samples':self.samples}
    if op=='solve':
        if self.motion.job: raise ValueError('请先停止实物运动，再计算安装方向')
        q,residual=solve_mount(self.samples)
        set_calibration(self.profile,self.imu_config['model'],mount=q,mount_valid=True); self.revision+=1
        return {'message':'安装方向已算出并预览，请倾斜核对后保存','residual_deg':residual,'mount':q}
    raise ValueError('未知操作')
