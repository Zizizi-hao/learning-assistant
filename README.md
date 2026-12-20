# MLA 多模态学习助手

在 Windows 上听课、看科研讲解时，MLA 可以实时转写系统音和麦克风，框选课件截图，并把截图与前后讲解整理成图文笔记。语音识别使用本机 NVIDIA 显卡，支持简体中文、英文和中英混说。

**[下载 Windows x64 安装包（约 64 MB）](https://github.com/Zizizi-hao/learning-assistant/releases/download/v1.0.1/MLA-Setup-1.0.1-x64.exe)** · [版本说明与校验文件](https://github.com/Zizizi-hao/learning-assistant/releases/tag/v1.0.1) · [使用手册](docs/usage.md)

当前预发布版为 `v1.0.1`，安装包实测大小为 63,950,045 字节。开发者可以[下载 main 源码 ZIP](https://github.com/Zizizi-hao/learning-assistant/archive/refs/heads/main.zip) 或按下方说明克隆仓库。

**v1.0.1 新增自动截屏功能**。在课程设置中提前框选固定监视区域，启用自动候选截图后，MLA 会在本机结合课件画面变化与中英文语音重点筛选候选图。用户可在「AI 候选」中采纳并解析、仅保留原图或忽略。未采纳候选仅留在本地，不调用 Agent、不进入课后笔记或飞书同步。紧凑和悬浮窗仅显示待处理数量。

## 操作演示

[![伴学工作台，左侧显示实时字幕，中间展示截图解析，右侧设置课程和音源](asserts/interface.png)](asserts/interface.png)

以「ROS 入门」为例，展开任一步查看动图。点击图片可以查看原图。

<details>
<summary><strong>01　开始听课，查看实时字幕</strong></summary>

选择系统音、麦克风或混合音源，输入课程名称，点击「开始听课」。讲解会逐段出现在左侧字幕区。

[![输入课程名称并开始听课，工作台显示实时转写](asserts/01开始记录.gif)](asserts/01开始记录.gif)

</details>

<details>
<summary><strong>02　框选课件，保存重点画面</strong></summary>

遇到需要回看的图表或公式，点击「框选截图」或按 `Ctrl+Shift+S`。框选后，工作台会把截图和前后的讲解关联起来。

[![框选的课件出现在截图卡片中，系统继续收集后续讲解](asserts/02截图保存.gif)](asserts/02截图保存.gif)

</details>

<details>
<summary><strong>03　结束听课，生成图文笔记</strong></summary>

点击「结束听课」，等笔记生成后进入「课后笔记」。可以直接查看本地笔记，也可以选择已配置的 Agent 生成汇总。

[![结束听课后打开课后笔记，查看课程信息和截图精讲](asserts/公开版/03听课结束-整理笔记.gif)](asserts/公开版/03听课结束-整理笔记.gif)

</details>

<details>
<summary><strong>04　回看本地笔记，核对截图和讲解</strong></summary>

在笔记和实时课堂之间切换，对照课件原图、解析结果和转写内容。需要离线保存时，可下载 Markdown 文件或包含原图的 ZIP。

[![切换笔记与课堂视图，对照课件截图、解析表格和原始讲解](asserts/公开版/04笔记内容-本地.gif)](asserts/公开版/04笔记内容-本地.gif)

</details>

<details>
<summary><strong>05　同步到飞书知识库（可选）</strong></summary>

登录 `lark-cli` 并配置知识库父节点后，点击「同步到飞书」。校验完成后，点击「打开飞书文档」查看摘要、流程图和课件截图。

[![同步笔记并打开飞书文档，浏览核心结论、流程图与截图精讲](asserts/公开版/05将笔记同步到飞书.gif)](asserts/公开版/05将笔记同步到飞书.gif)

</details>

## 安装要求

- Windows 11 x64，建议使用 Edge 或 Chrome。
- 支持 CUDA 12 和 FP16 的 NVIDIA GPU，建议 8 GB 或更多显存，并安装兼容驱动。当前版本仅支持 GPU 转写。其他占用显存的应用可能影响启动。
- 建议在系统盘预留至少 10 GB 空间。首次运行需要访问 PyPI 的文件下载服务和 Hugging Face，完整下载量约 3 GB，含运行库和约 1.62 GB 的语音模型。

## 第一次使用

1. 双击安装程序，按向导安装到当前 Windows 用户，按需创建桌面快捷方式。
2. 打开「MLA 多模态学习助手」。启动窗口会检查 NVIDIA 驱动、准备运行库、校验模型并执行 GPU 试解码。初次运行请等待进度完成，后续启动可复用缓存。
3. 浏览器自动打开本机课堂页面。选择系统音、麦克风或混合音源，填写课程名称后开课。
4. 点击「框选截图」保存重点画面。停课后进入「课后笔记」，下载 Markdown 或包含原图的 ZIP。

还可在开课前设置监视区域并勾选「启用自动候选截图」。区域固定在桌面坐标，切换或遮挡窗口可能改变抓取内容；显示器拓扑变化时监视会暂停，重新框选即可恢复。详见[使用手册中的自动候选截图](docs/usage.md#41-自动候选截图)。

基础功能无需自行安装 Python、Node.js 或 Git。截图识别和 AI 汇总需要另行配置并登录 Codex CLI。同步到飞书需要登录 lark-cli 并设置有写入权限的知识库父节点。通过 npm 安装的 CLI 仍需对应的 Node.js 环境。

## 日常使用与更新

- 关闭浏览器后本机服务仍在运行。请先结束课程，随后从启动窗口或系统托盘选择「退出」。
- 从托盘可重新打开主界面、打开笔记目录或查看发布版本。更新时先退出旧版，再运行新版安装程序。
- 课程、图片、模型及缓存保存在 `%LOCALAPPDATA%\MultimodalLearningAssistant\`。升级和卸载默认保留这些数据。
- 语音在本机转写。选择外部 AI 服务后，相关截图与讲解会发送给对应服务。点击飞书同步后，笔记会发送到你选择的知识库。

## 常见问题

| 情况 | 处理方法 |
| --- | --- |
| 端口被占用 | 退出旧版 MLA 或使用本机 8765 端口的开发服务，再重试。 |
| 模型或运行库下载失败 | 检查网络和可用空间，点击「重试」。已完成的组件会复用，语音模型支持断点续传。 |
| GPU 解码失败 | 核对显卡驱动和可用显存，关闭其他占用显存的程序后重试。 |
| 字幕漏掉专业术语 | 中英连续混说可能出现漏词，重要术语请结合原图核对。 |

当前为早期测试版，安装程序尚未进行 Windows 代码签名。反馈问题时请附上版本号、显卡型号和简要复现步骤，并隐去课程内容、账号信息及飞书链接。

## 从源码运行

在 Windows 11 x64 上准备 Git、Python 3.13 x64、Node.js 24、cuBLAS 12 和 cuDNN 9。使用安装包的用户可以跳过本节。开发服务和桌面版共用本机端口，请先退出桌面版。

```powershell
git clone https://github.com/Zizizi-hao/learning-assistant.git
Set-Location learning-assistant
.\scripts\setup_env.ps1
.\scripts\dev.ps1
```

安装脚本会创建 `.venv`，安装前后端依赖，准备锁定版本的 large-v3-turbo 模型并测试 GPU 解码。找不到 CUDA 运行库时，按[使用手册](docs/usage.md)设置 `MLA_CUDA_DLL_DIR` 或 `MLA_CUDA_DLL_DIRS`。启动后访问 <http://127.0.0.1:8765/>，在终端按 `Ctrl+C` 停止。

### 源码导航

| 目录 | 内容 |
| --- | --- |
| [backend/app](backend/app) | FastAPI 服务、WASAPI 采集、GPU 转写、截图和笔记导出 |
| [frontend/src](frontend/src) | React 与 TypeScript 课堂界面、实时字幕和课后笔记 |
| [scripts/windows](scripts/windows) | 桌面启动器、托盘、首次运行下载与安装包构建 |
| [prompts](prompts) 和 [templates](templates) | 截图解析、课后汇总和 Markdown 笔记模板 |
| [tests](tests)、[samples](samples) 和 [eval](eval) | 自动化测试、合成示例与端到端评测脚本 |
| [系统设计](docs/architecture/system-design.md) 和 [接口契约](docs/architecture/api-and-schema.md) | 音频与截图处理流程、REST、WebSocket 和数据结构 |

### 运行测试

环境就绪后，在仓库根目录运行以下命令。

```powershell
.\.venv\Scripts\python.exe -m pytest -c backend/pyproject.toml tests -q
npm.cmd --prefix frontend run test
npm.cmd --prefix frontend run build
```

前端构建包含 TypeScript 类型检查。另有 [端到端评测脚本](eval/run_e2e.py)，会操作音频设备与屏幕并调用 Codex。设置 `MLA_EVAL_FEISHU_PARENT` 或传入 `--feishu-parent` 可能在指定知识库创建文档。上面的测试命令不运行该脚本。

[自动候选截图评测脚本](eval/run_auto_capture_eval.py) 可复测视觉与语音触发、候选采纳、真实桌面框选、GDI 抓屏与双路 WASAPI 并发、GPU 及本地服务。脚本使用独立临时课程数据目录，复用本地语音模型；若 8765 已被占用，会改用临时测试端口。可通过 `MLA_CHECK_EXE` 指定需要校验的已安装程序。

### 构建 Windows 安装包

使用带 Tcl/Tk 的 Python 3.13 x64 和包含简体中文语言文件的 Inno Setup 7.1.1。以下命令从仓库根目录运行，请按实际安装位置填写 `ISCC.exe` 路径。

```powershell
py -3.13 -m venv .\scripts\windows\build\venv
$python = (Resolve-Path .\scripts\windows\build\venv\Scripts\python.exe).Path
& $python -m pip install -r backend/requirements.txt pyinstaller==6.22.3 pyinstaller-hooks-contrib==2026.11 pystray==0.19.5 six==1.17.0
npm.cmd --prefix frontend ci
.\scripts\windows\build.ps1 -Python $python -Iscc 'C:\Build\Inno\ISCC.exe'
```

安装程序和 `SHA256SUMS.txt` 会生成在 `scripts/windows/dist/<版本号>/`。
