# Qduck

RK3576 Quectel Pi M2 机械鸭应用代码。这里按留存的源码和板端应用文件重建版本，便于本地比较、回退和排查问题。各版本均需单独验收。

- `runtime/` 包含运动控制、手柄、传感器和通信程序。`models/` 保存 XGO 权重与校验清单。
- `web/` 是网页控制端，`calibration/` 是标定程序，`deploy/setup/` 包含连接设置、蓝牙和风扇控制。
- `config/` 只有未标定模板，禁止覆盖实机配置。`deploy/` 中也保留了上游通用工具，不能直接用作 M2 整机恢复。
- 这是应用源码仓库。系统镜像、SDK、设备标定、个人网络配置、配对记录和编译产物均不入库。

早期组件文档沿用 EasyDuck 上游约定，可能引用其他平台或未收录的文档。授权记录见 [LICENSE](LICENSE)、[NOTICE](NOTICE) 和 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。再分发前需另行核对各模型及依赖的授权。
