"""Default templates and offline image installation; no board/device access."""
import copy,json,sys,tempfile,tomllib,unittest
from pathlib import Path
from argparse import Namespace
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'calibration'));sys.path.insert(0,str(ROOT/'deploy'))
from calibration_math import IDS,validate_profile
from imu import calibration as imu_calibration
from server import App,reference_aligned
import install

class DefaultCalibrationTests(unittest.TestCase):
    def test_both_profiles_are_pending(self):
        for profile in ('examples','board'):
            with self.subTest(profile=profile):
                cfg=ROOT/'config'/profile
                v=json.loads((cfg/'visual_calibration.json').read_text())
                validate_profile(v)
                self.assertFalse(reference_aligned(v));self.assertIsNone(v['saved_at'])
                self.assertEqual(set(v['limits_pending']),set(IDS))
                self.assertEqual(set(v['zero'].values()),{2048})
                self.assertTrue(all(x==[0,4095] for x in v['lim'].values()))
                for m in ('lsm6dsv16x','bno085'):
                    imu=imu_calibration(v,m);self.assertFalse(imu['mount_valid'])
                    self.assertEqual(imu['mount'],[1,0,0,0]);self.assertEqual(imu['gyro_bias'],[0,0,0])
                self.assertFalse(tomllib.loads((cfg/'robotd.toml').read_text())['policy']['enabled'])
    def test_missing_visual_profile_does_not_inherit_confirmed_imu(self):
        with tempfile.TemporaryDirectory() as d,patch('threading.Thread.start'):
            app=App(Namespace(baseline=str(ROOT/'config/examples/zero_pos.json'),profile=str(Path(d)/'absent.json'),mock=True,port='unused'))
            self.assertFalse(reference_aligned(app.profile))
            self.assertEqual(set(app.profile['limits_pending']),set(IDS))
            self.assertFalse(imu_calibration(app.profile,'lsm6dsv16x')['mount_valid'])
    def test_fresh_image_uses_pending_templates(self):
        for profile in ('examples','board'):
            with self.subTest(profile=profile),tempfile.TemporaryDirectory() as d:
                d=Path(d);bins=d/'bins';bins.mkdir()
                for name in install.BINS:(bins/name).write_bytes(b'offline test binary')
                target=d/'image-root';backup=install.apply(target,profile,bins);install.verify(target,backup/'manifest.json')
                for name in ('visual_calibration.json','zero_pos.json'):
                    self.assertEqual((target/'etc/robot'/name).read_bytes(),(ROOT/'config'/profile/name).read_bytes())
                self.assertFalse(tomllib.loads((target/'etc/robot/robotd.toml').read_text())['policy']['enabled'])
    def test_upgrade_preserves_existing_machine_bytes(self):
        for profile in ('examples','board'):
            with self.subTest(profile=profile),tempfile.TemporaryDirectory() as d:
                d=Path(d);bins=d/'bins';bins.mkdir()
                for name in install.BINS:(bins/name).write_bytes(b'offline test binary')
                target=d/'image-root';cfg=target/'etc/robot';cfg.mkdir(parents=True)
                visual=json.loads((ROOT/'config/examples/visual_calibration.json').read_text());visual['zero']['34']=2307;visual['limits_pending']=[21];visual['imu']['mount_valid']=True
                existing={'visual_calibration.json':json.dumps(visual).encode(),'zero_pos.json':b'{"machine":"own baseline"}', 'robotd.toml':b'# own machine config\n'}
                for name,data in existing.items():(cfg/name).write_bytes(data)
                install.apply(target,profile,bins)
                for name,data in existing.items():self.assertEqual((cfg/name).read_bytes(),data)

if __name__=='__main__':unittest.main()
