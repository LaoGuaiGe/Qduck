# Qduck

RK3576 Quectel Pi M2 机械鸭应用代码。这里按留存的源码和板端应用文件重建版本，便于本地比较、回退和排查问题。各版本均需单独验收。

- `runtime/` 包含运动控制、手柄、传感器和通信程序。`models/` 保存 XGO 权重与校验清单。
- `web/` 是网页控制端，`calibration/` 是标定程序，`deploy/setup/` 包含连接设置、蓝牙和风扇控制。
- `config/` 只有未标定模板，禁止覆盖实机配置。`deploy/` 中也保留了上游通用工具，不能直接用作 M2 整机恢复。
- 这是应用源码仓库。系统镜像、SDK、设备标定、个人网络配置、配对记录和编译产物均不入库。

早期组件文档沿用 EasyDuck 上游约定，可能引用其他平台或未收录的文档。授权记录见 [LICENSE](LICENSE)、[NOTICE](NOTICE) 和 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。再分发前需另行核对各模型及依赖的授权。

## 回退与对照

下面是从开发留档重建的代码节点。提交时间是入库时间。版本号只能定位代码，不能证明机械动作正常。

| 提交 | 适合核对的内容 | 留档 robotd SHA-256 前 12 位 |
| --- | --- | --- |
| cf7ea04650 | M2 原版 XGO，含手柄、风扇和设置页 | 195b46ab8416 |
| 203e468d89 | 单独对比引入 DoMi 第二版站立和行走的修改 | 未单独确认 |
| 146f6de199 | 加入 IMU 数据连续读取 | df7db07bfcaa |
| 778a21c6b6 | 加入 IMU 启动恢复，尚未加入跨圈保护变更 | 44f61bab0cf2 |
| 32cc5317b5 | 跨圈保护版本 | e59d2ac7428d |
| a8dbc2963f | 上述运动程序配合后续网页预览、断力提示及应答处理 | e59d2ac7428d |

用 `git worktree add --detach ../Qduck-xgo cf7ea04650` 将原版取到旁边的空目录。用 `git diff 778a21c6b6 32cc5317b5 -- runtime` 单独查看跨圈保护变更。以上操作只影响本地 Git。实机左腿后翘的原因仍待查证，不能用此仓库还原某台设备的历史标定、舵机寄存器或 Wi-Fi。

## 离线检查

在仓库根目录操作。Linux 构建依赖原有 Docker 构建容器、Rust 1.89 或以上版本、Cargo 离线缓存及对应编译工具。ARM64 构建还需要交叉编译器和目标系统依赖。详见 [build.sh](build.sh)。运行第二版程序需要匹配的 ONNX Runtime 动态库。板测时使用 1.23.2，策略目录位于 `/opt/robot/domi-v2-test/policies`，启动参数为 `--domi-walk`。

```sh
(cd models && sha256sum -c SHA256SUMS)
(cd policies && sha256sum -c sha256.txt)
(cd runtime && cargo test --locked --offline -p duck-control --lib && cargo test --locked --offline -p robotd --bin robotd)
PYTHONPATH=web python3 -B -m unittest discover -s web/tests
python3 -B -m unittest discover -s config/tests
python3 -B -m unittest discover -s deploy/tests -p test_bluez_pair.py
node web/tests/controls.test.cjs
node --test web/tests/home-preview.test.cjs web/tests/torque-reasons.test.cjs
```

`tests/evidence/` 保存了 77 帧短样本和 1765 帧完整仿真输入、参考输出及其来源。数值回放需要 Python 3.11 以上、NumPy 和适用于本机的 ONNX Runtime。先设置 `ORT_DYLIB_PATH`，再运行 `bash build.sh native`。选择一个尚不存在的输出目录。

```sh
python3 -B tests/motion_replay.py compare --runner build/native/bin/domi-walk-replay --policies policies --reference tests/evidence/compact --out build/compare-compact
```

离线测试只检查程序行为和数值输出。`deploy/switch-walking.py` 是早期临时切换工具，仅管理 `/run/systemd/` 下的覆盖设置。板测用的持久启动配置位于 `/etc/systemd/`，既不会随 Git 切换，也不能由临时切换工具完整恢复。
