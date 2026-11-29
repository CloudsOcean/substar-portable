# Third-party notices

Substar 的 Python 依赖及其许可证由对应上游项目声明，包括 FastAPI、Starlette、Uvicorn、Pydantic、Requests、orjson、NumPy、python-multipart、cryptography、cffi 与 pycparser。

Windows 包在 runtime/ffmpeg/bin 中提供 FFmpeg 9.0.2 和同一构建的 ffprobe，使用 GPLv3 或更高版本。NVIDIA 编码接口使用 nv-codec-headers n11.1.5.3，CPU H.264 和 HEVC 编码分别使用 x264 和 x265。FFmpeg 的许可文件位于 runtime/ffmpeg，源码归档、构建配置和依赖来源记录位于 runtime/ffmpeg/source。

- https://ffmpeg.org/legal.html
- https://ffmpeg.org/download.html
- https://github.com/FFmpeg/nv-codec-headers
- https://github.com/ffmpeg-builds/FFmpeg-Builds

云端模型及服务不随本软件分发，其条款由阿里云百炼、Qwen、DeepSeek 或用户自行配置的兼容服务提供方决定。

中文参考稿匹配使用 pypinyin 0.55.0（MIT License）；完整许可证随 Python 运行时的 pypinyin 包元数据分发。

## DeepSeek Harness

编辑页内置 Agent 使用官方 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 的 `sdk-minimal` profile，固定源码提交 `841f76d3c51966375ebed9b25512ebce4ac02079`，仓库版本 `0.2.3-alpha.3`，Python SDK/runtime 版本 `0.2.3a3`。

上游采用 MIT License，Copyright (c) 2026 DeepSeek。SDK 和 runtime wheel 均包含 `dist-info/licenses/LICENSE`；runtime wheel 同时包含上游 `THIRD_PARTY_NOTICES.md`。Windows 构建从固定的官方源码生成并验证这两个 wheel 后再随 Python 运行时分发，不包含模型权重。

Windows Agent includes Koffi 3.1.1 (MIT). The native addon license is bundled at substar_core/agent/KOFFI-LICENSE.txt.
