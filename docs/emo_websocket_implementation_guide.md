# Emo 实时播放对接

播放器和遥控器通过 Socket.IO 的 `/emo` 命名空间认证、注册并交换 V2 消息。控制请求使用已协商能力、设备身份和播放上下文。网页播放器位于 `/player`，遥控器位于 `/control`。

- [第三方遥控器的注册、设备发现和点播流程](third-party-remote-controller.zh-CN.md)
- [V2 消息契约与播放器要求](../specs/emosonic_strict_v2_socketio_server_contract.md)
- [内置网页播放器和遥控器](emosonic_web_strict_v2.rst)
