# Maxwell Winding Post-Processor

![Python](https://img.shields.io/badge/Python-3.9%2B-blue)
![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey)
![GUI](https://img.shields.io/badge/GUI-Tkinter-orange)
![License](https://img.shields.io/badge/License-MIT-green)

> A desktop GUI that turns tedious Ansys Maxwell post-processing into one-click batch jobs —
> sectioning, current integration, Ohmic-loss sweeps, and lumped-parameter (RL matrix / T-equivalent)
> extraction — **without** destroying your solved results.

面向 **Ansys Maxwell / AEDT** 的 PCB 绕组 / 变压器仿真后处理工具。把原本要在 AEDT 里反复手点的操作
（剖切面、场计算器电流积分、OhmicLoss 扫描、矩阵提取与集总等效）做成批量一键操作，
并且**全程保护已求解的结果文件**。

> ⚠️ **第一次用？先读下面这一节** —— 它依赖 PyAEDT 与一个正在运行的 Ansys AEDT，
> 前置条件（Ansys 环境、PyAEDT 配置、需要哪些 wheel、Python 环境）都写全了。

---

## 🧰 前置条件（Prerequisites）—— 先读这一节

本程序的 AEDT 相关功能**依赖 PyAEDT**（Ansys 官方 Python SDK）**与一个正在运行的 Ansys AEDT**。
下面按「装什么 → 怎么配 → 怎么验」一次讲全。只想用 `matrix等效` 那个离线 tab 的话，**直接跳到 §8**。

### 1. 先搞清楚：这里有两个解释器

GUI 在拉起后端任务时是**另起子进程**跑的，所以「跑界面的 Python」和「连 AEDT 的 Python」可以是两个。

| 角色 | 必须具备 | 干什么 | 不需要 |
|---|---|---|---|
| **GUI 进程** | Python + **tkinter** + numpy + matplotlib + pillow | 界面、柱状图、matrix 等效离线计算 | ❌ PyAEDT |
| **后端进程** | Python + **PyAEDT** + numpy | 连 AEDT：扫描 / OhmicLoss / 电流积分 / 剖面 / 场图 / 温度 | ❌ tkinter |

- 两者**可以合并**成一个解释器（同时装 tkinter + pyaedt 即可）。
- 但 venv 只带 pip/setuptools，**默认没有 tkinter** —— 所以「用官方安装包建 venv」
  会天然形成**两个解释器**的形态。本项目默认就是这个形态：
  GUI 用系统 Python（有 tkinter），后端指向 `env\Scripts\python.exe`（有 PyAEDT）。
- 🔴 **别试图用一个**：把 GUI 也用 `env\Scripts\python.exe` 启动会直接报 `No module named 'tkinter'`。

### 2. 版本要求

| 组件 | 要求 | 本机实测（2026-10） |
|---|---|---|
| 操作系统 | Windows 10/11 x64 | Windows 11 26200 |
| **Ansys AEDT** | **2021 R2 及以上** | **2026 R1**（`v261`）；另在 2023 R1 上验证过 |
| Python | **3.9 ~ 3.13** | GUI 3.12.0（tkinter 8.6）/ 后端 3.13.14 |
| **PyAEDT** | **≥ 0.9**（后端子进程用） | **1.4.0** |
| numpy | ≥ 1.24 | 2.5.2 |
| matplotlib | ≥ 3.5（柱状图必需） | 3.11.1 |
| pillow | 任意（侧边栏图标，缺了图标空白） | 12.3.0 |

> AEDT 学生版 / 个人学习版（PLE）**可用** —— 本机用的就是 PLE 许可。

### 3. 装 Ansys AEDT

1. 到 <https://www.ansys.com/> 的 **Ansys Electronics Desktop** 下载页获取安装包。
2. 安装后目录形如：
   ```
   D:\Program Files\ANSYS Inc\v261\AnsysEM\ansysedt.exe
   ```
   `v` 后面的三位数 = 版本：`v251` = 2025 R1、`v261` = 2026 R1。
3. 启动一次 AEDT，随便开一个 Maxwell 3D 工程、画个圆能成功 —— 说明许可没问题。
4. **确认 gRPC 端口**：本项目按 **50051** 连（AEDT 的默认 gRPC 端口）。
   连不上的排查顺序：
   - 先确认 AEDT **正在运行** —— 本项目**不会**替你拉起 AEDT 窗口；
   - 探一下端口在不在听（输出 `0` = 通）：
     ```bash
     python -c "import socket;s=socket.socket();s.settimeout(2);print(s.connect_ex(('127.0.0.1',50051)))"
     ```
   - 端口不一致 → **两个文件都要改**：`aedt_gui.py` 和 `aedt_env.py` 里**各有一个**
     `GRPC_PORT`（前者是字符串，传给后端子进程；后者是整数，给 PyAEDT 用）。只改一处会出现「界面按 50051 发、后端连别的端口」。

### 4. 🔴 改 `aedt_env.py` 适配你的 AEDT（换机器最容易漏的一步）

PyAEDT 是通过 **`ANSYSEM_ROOT<版本号>` / `AWP_ROOT<版本号>` 环境变量或注册表**去发现 AEDT 的。
本项目为了可控，在 `aedt_env.py` 顶部**显式写死**了这两项：

```python
AEDT_VERSION = "2026.1"                                       # 你的 AEDT 版本
AEDT_ROOT    = r"D:\Program Files\ANSYS Inc\v261\AnsysEM"     # 你的安装路径
GRPC_PORT    = 50051
```

连上之前请把它们改成你机器上的实际值（`connect()` 会自动 `ANSYSEM_ROOT261` 塞进环境）。

> 路径/版本写错的典型症状：PyAEDT 拼出不存在的 `...\build_output\64Release\PyDesktopPlugin.dll`
> 然后崩在导入阶段。`aedt_env.py` 里还带了一个 `fix_env()`，会清掉指向已删目录的
> 旧版残留变量（如 `ANSYSEM_ROOT231`）—— 如果你机器上装过多个版本，这个机制值得保留。

### 5. 配 PyAEDT（装哪些 wheel）

PyAEDT 是**纯 pip 包**，不需要单独装 Ansys Python SDK；它是靠 gRPC 去驱动你已装好的 AEDT。

```bash
# 建议用 venv，别往系统 Python 里塞
py -3.13 -m venv env
env\Scripts\python.exe -m pip install -U pip

# 装 PyAEDT + numpy（国内加清华镜像快很多；失败会自动回落官方源，见 install.py）
env\Scripts\python.exe -m pip install pyaedt numpy -i https://pypi.tuna.tsinghua.edu.cn/simple
```

**pyaedt 会自动带下来这些 wheel（不用手装）**：

| wheel | 作用 | 本机版本 |
|---|---|---|
| `ansys-tools-common` | Ansys 公共工具 | 0.5.2 |
| `grpcio` / `protobuf` | 与 AEDT 的 gRPC 通信 | 1.83.0 / 6.33.6 |
| `pyedb`（+`ansys-edb-core`/`ansys-api-edb`） | EDB / 版图 | 0.3.3 / 0.3.2 |
| `pydantic` / `jsonschema` | 参数与 schema 校验 | 2.x / 4.x |
| `psutil` | 找 AEDT 进程 | 7.2.2 |
| `pyyaml` / `tomli-w` / `defusedxml` | 配置解析 | — |
| `numpy` | 数值 | 2.5.2 |

**GUI 侧还要装三样**（`pyaedt` 不带它们 —— 注意装到**「跑界面的那个解释器」**上，
不是 `env\`；两者是同一个解释器时就装一起）：

```bash
# 下面用系统 Python 举例，换成你自己的 GUI 解释器路径
py -3.12 -m pip install numpy matplotlib pillow
```

> 若你选择「一个解释器通吃」（同时有 tkinter + pyaedt），那就把
> `pyaedt numpy matplotlib pillow` 一次性装到它上面，`aedt_gui_config.json` 也指向它。

**不用装的**：`pyaedt[graphics]` 那一坨（`pyvista` / `vtk` / `frmesh`…）。本项目不做 3D 渲染，
柱状图走 matplotlib。同理 `pyaedt[dotnet]` / `[jupyter]` / `[all]` 都用不上。

> `aedt_gui.py` / `indcalc_core.py` 遇到缺 matplotlib 或 pillow **不会崩**，只会降级
> （柱状图退化成 Canvas、侧边栏图标空白）—— 但建议装上。

### 6. 把 GUI 与后端接起来

**方式 A：一键（新机器推荐）**

```bash
双击 install.bat          # 或 python install.py
```

它会依次：① 检查 Python≥3.9 与 tkinter → ② 建 `env\` → ③ 升 pip →
④ 装 `numpy + pyaedt`（可选「完整 / 最小 / 跳过」）→ ⑤ 写 `aedt_gui_config.json`
把后端解释器指到 `env\Scripts\python.exe` → ⑥ 建桌面快捷方式。

**方式 B：手动**：GUI 顶部 **「环境设置」** 填后端解释器完整路径，例如
```
E:\AI_workspace\pyaedt\env\Scripts\python.exe
```
它会存进 `aedt_gui_config.json`，下次自动带出。

### 7. 连上之后怎么验（30 秒）

```bash
# ① 后端解释器：能 import pyaedt 吗（纯离线，不连 AEDT）
env\Scripts\python.exe -c "import sys, pyaedt, numpy; print(sys.version.split()[0], pyaedt.__version__, numpy.__version__)"

# ② GUI 解释器：tkinter + 画图 + 图标依赖齐不齐
py -3.12 -c "import tkinter, numpy, matplotlib, PIL; print('gui deps ok')"
```

③ **打开 AEDT** → 打开目标工程 → 把要处理的设计**点成激活设计**
   → GUI 里点 **「扫描当前设计」**。
   能列出 copper 实体 / 场计算器变量 = 链路通了。

④ 报 `gRPC 端口 50051 没有监听` → AEDT 没开或端口不对（见 §3）；
   报 `No module named 'tkinter'` → 用错解释器了（见 §1）；
   报 `No module named 'pyaedt'` → 后端解释器指错了（见 §6）；
   报 `PyDesktopPlugin.dll` → `aedt_env.py` 的版本/路径不对（见 §4）。

### 8. 只想用「matrix等效」（离线那半）

那个 tab 是**纯 numpy 离线计算**：不连 AEDT、不需要 PyAEDT、不需要任何许可。

```bash
pip install numpy        # 就这一条
```

把结果目录里的 `*_PAR*.sd`，或 Maxwell 导出的矩阵文本拷过去就能算。
出差带台没装 Ansys 的笔记本照样用。


## 📸 界面

![GUI 主界面](docs/screenshot.svg)

> 首图为矢量界面示意（`docs/screenshot.svg`）。想换成真机截图：直接在 GitHub 仓库页面
> 把 PNG 拖进 `docs/` 目录即可（网页端上传不受本地加密影响），然后把上面的文件名改成
> `docs/screenshot.png`。

九个功能页：

| Tab | 作用 |
|---|---|
| **Ohmic Loss 积分** | 批量对选中 copper 实体做欧姆损耗积分，写回设计变量/命名表达式 |
| **损耗柱状图** | 把损耗结果直接画成柱状图（真机验证过：Σ 与 Maxwell 报告一致） |
| **电流积分** | ⚡ 剖面 → 场计算器电流积分 → Maxwell 内建 Rectangular Plot（X = Phase）一条龙 |
| **剖面 / Sheets** | 批量创建 **Non-model** 剖切片体（见下方安全须知） |
| **场计算器变量** | 批量创建/管理场计算器命名表达式 |
| **体积排序 / 匹配** | 按体积排序实体、跨设计匹配同名/同体积对象 |
| **电流密度场图** | 批量导出 J 场图 |
| **温度赋值** | 按材料/实体批量赋温度，用于温升耦合 |
| **matrix等效** | 离线读取 `.aedtresults`，解析 RL 矩阵 → 端口串并联 → T 型等效 / 三端口 LLC 均流 |

---

## ✨ 几个值得一提的点

### 1. 不会毁掉你的仿真结果
AEDT 一旦发现「模型变了」就会判定解失效，并把 `<工程>.aedtresults/<设计>.results/` **物理删除**（不进回收站）。
PyAEDT 的高层 API（`modeler.section()` / `separate_bodies()`）内部硬编码了 `NewPartsModelFlag:="Model"`，
一旦调用，几个小时的求解就没了。

本项目所有剖切操作都走底层命令并**显式传 `"NonModel"`**，片体不参与网格，因此不触发失效；
保存前后还会比对结果目录指纹，异常直接拒绝保存。

### 2. matrix等效：不连 AEDT 也能算
不需要导出报表。直接解析结果目录里的纯文本：

```
<工程>.aedtresults/<设计>.results/DV*_SOL*_PAR<MatrixID>_V*.sd
```

数据行长这样：

```
6.500000e+05 M([1 1]5.408e-08)MR([1 1]7.52e-02)MI([1 1]2.21e-01)NSI(6.5e5)
```

- `M([i j]v)` → 电感矩阵（H）
- `MR([i j]v)` → 阻抗实部 = 交流电阻（Ω）
- `MI([i j]v)` → 阻抗虚部 = ωL（Ω）

自洽校验：`MI / (2π·650 kHz) = 5.40802e-08 H`，与 `M` 偏差 0.000%。

拿到矩阵后可以：定义端口（段间串/并联 + 段内并联支路 + 逐层反接）、做逆电感消去、
算 T 型等效（k, n, Lkp, Lks, Lm，副边漏感折算到原边）、扫 k12 看副边并联均流。
**改电阻/电感单位，结果实时跟着变**（内部始终存 SI 值，显示层换算）。

### 3. 界面所有内容框都能拖
结果框、堆栈框、候选实体框……凡是内容可能变多的，都做成了可拖动分隔条（`tk.PanedWindow`），
不是"跟着主窗口缩放"那种假拉伸。

---

## 🛠 环境要求

版本、wheel 清单、`aedt_env.py` 适配、双解释器关系 —— 全部在文首
**「🧰 前置条件」** 一节（就在文首），这里不再重复。

---

## 🚀 快速开始

```bash
# 1. 拿到代码
git clone https://github.com/LeeLeeLeez/maxwell-post-gui.git
cd maxwell-post-gui

# 2. 装依赖（完整说明见文首 §5）
pip install numpy matplotlib pillow   # GUI 侧：matrix等效 + 柱状图 + 侧边栏图标
pip install pyaedt                    # 后端侧：连 AEDT（自带 grpcio/protobuf 等）

# 3. 启动
python aedt_gui.py
# 或者静默启动（无控制台黑窗）
pythonw aedt_gui.py
# Windows 也可以直接双击 run_aedt_gui.bat
```

1. 打开 AEDT，把目标工程设计设为当前激活设计（GUI 只操作当前激活设计，不会帮你切工程）。
2. 在 GUI 里点「扫描当前设计」，选中要处理的 copper 实体。
3. 切到对应 Tab 执行操作。

> 后端子进程通过 gRPC 与 AEDT 通信，默认端口 `50051`。
> 若改了端口，`aedt_gui.py` 与 `aedt_env.py` 里**两处 `GRPC_PORT` 都要改**。

---

## 🧳 换一台电脑部署

**推荐：从 GitHub 拿，别用 U 盘拷。** 某些公司机器装了 DLP 透明加密，本机散落的
`.py` 在Explorer看来可能是密文，拷到新机器也是密文。仓库里的才是干净的明文。

```bash
# 新电脑上
git clone https://github.com/LeeLeeLeez/maxwell-post-gui.git
cd maxwell-post-gui
pip install -r requirements.txt
python aedt_gui.py
```

不想装 Python 环境的话：到 Releases 页面下载 `MaxwellPost.exe`，
**连同仓库里的 `aedt_gui_backend.py` / `current_integral_pipeline.py` /
`aedt_env.py` / `section_cs.py` / `indcalc_core.py` 一起放在同一个目录**（后端是靠
子进程跑这些脚本的，缺了 AEDT 相关的 tab 就动不了）。

### 新机器上必须确认的三件事

| 项 | 说明 |
|---|---|
| **解释器路径** | GUI 默认找同目录 `env\Scripts\python.exe`。新机器多半没有，启动后到顶部「环境设置」里手动指定装了 PyAEDT 的那个 `python.exe` |
| **AEDT 已在运行** | 先打开 AEDT、打开目标工程并把要处理的设计设为激活，再点「扫描当前设计」 |
| **gRPC 端口** | 默认 `50051`。不一致时改 `aedt_gui.py` 和 `aedt_env.py` 里**两处** `GRPC_PORT` |

### 只用 matrix等效 的话

那个 tab 是纯 numpy 离线计算，不连 AEDT、不需要 PyAEDT：把结果目录里的
`*_PAR*.sd` 或 Maxwell 导出的矩阵文本拷过去就能算。
换台没装 Ansys 的笔记本出差时用得很顺手。

## 📦 打包成 exe（可选）

仓库里带了现成的 PyInstaller 配置 `MaxwellPost.spec`：

```bash
pip install pyinstaller
pyinstaller MaxwellPost.spec --noconfirm --clean
# 产出：dist/MaxwellPost.exe（约 22 MB）
```

三个要注意的地方：

1. **必须用带 tkinter 的 Python 打包**（有些 venv 里的 Python 没装 tkinter，打出来跑不起来）
2. spec 的 `datas` 里必须带 `indcalc_core.py`，否则 matrix等效 页在 exe 里会找不到模块
3. exe 要放在**旁边有 `env\Scripts\python.exe`（装了 PyAEDT）**的目录里，AEDT 相关的 tab 才能干活；
   也可以在 GUI 顶部「环境设置」里手动指定解释器。
   matrix等效 是纯 numpy 离线计算，不依赖 AEDT，任何机器都能用。

## 📁 目录结构

```
.
├── aedt_gui.py                  # GUI 主程序（Tkinter，零 PyAEDT 依赖）
├── aedt_gui_backend.py          # 后端：扫描 / OhmicLoss（PyAEDT，子进程调用）
├── current_integral_pipeline.py # 后端：剖面 + 电流积分 + 报表一条龙
├── aedt_env.py                  # PyAEDT 环境封装（gRPC 连接、打开设计的守卫）
├── section_cs.py                # 坐标系 / 剖切面工具
├── indcalc_core.py              # 纯 numpy 集总计算：矩阵解析、端口化简、T 型等效
├── maxwell_m.ico                # 图标
├── run_aedt_gui.bat             # 静默启动
├── run_aedt_gui_debug.bat       # 带控制台启动（看 traceback 用）
└── docs/                        # 文档配图
```

`indcalc_core.py` 是纯计算模块，**不依赖 AEDT**，可以单独 import 用在自己的脚本里：

```python
import indcalc_core as ic
names, R, L = ic.parse_matrix_rl(text, r_unit="ohm", l_unit="uH")
Lp = ic.compute_port_matrix(L, layer_names, ports, keep_unused_open=True)
te = ic.compute_t_equiv(Lp, port_names, prim="P", sec="S")
print(te["k"], te["n"], te["Lkp"], te["Lks"], te["Lm"])
```

---

## ⚠️ 安全须知（务必先读）

1. **动几何前先备份。** AEDT 的 gRPC 接口没有可用的撤销栈 —— `oEditor.Undo` 不存在，
   `oProject.Undo()` 调用成功但状态零变化，GUI 里 Ctrl+Z 对脚本操作同样无效。
2. **`.aedt` 备份不含结果。** 结果在 `<工程>.aedtresults/<设计>.results/`，
   要保住结果必须单独拷整个 `.aedtresults` 目录。
3. **剖切一律 Non-model。** 本工具已强制，但若你手写脚本，别用
   `modeler.section()` / `separate_bodies()` 的默认参数。
4. 工具只操作**你当前激活的设计**，执行前请确认 AEDT 里的激活设计是对的。

---

## ❓ 常见问题

**Q：GUI 能连上但扫描不到实体？**
A：确认 AEDT 已打开工程并且目标设计是激活设计；确认 gRPC 端口一致（默认 50051）。

**Q：提示「未找到 indcalc_core / numpy」？**
A：把 `indcalc_core.py` 放在 GUI 同目录，或设置环境变量 `MAXWELL_MATRIX_CORE_DIR`
指向它所在目录；并安装 numpy。

**Q：matrix 结果读出来是 1×1？**
A：说明该设计的 Matrix 参数里只配了一个 Winding。到 Maxwell 的
`Excitations → Matrix` 里把需要的 Winding 都加进同一个 Matrix。

**Q：支持 Maxwell 2D 吗？**
A：当前面向 3D（AC Magnetic / Transient）。2D 的剖切与积分逻辑不同，暂未适配。

**Q：我的机器装了 DLP 透明加密，能直接用 git 提交吗？**
A：不能。非白名单进程（git.exe、PowerShell）读到的源文件是密文
（文件头 `%TSD-Header-###%`，大小被填充成 1024 的整数倍），git 会把它当二进制 blob
提交，仓库里就是一堆解不开的乱码 —— 而且被 git 判为 binary 后连 diff 都做不了。

   判断方法：`git add` 后 `git diff --cached --stat`，若显示 `Bin 0 -> 12288 bytes`
   而不是行数，说明踩中了这个坑。

   绕法：Python 在白名单里、读到的是明文，所以本仓库提供上传器
   直接调 GitHub REST API 建 commit，完全不用 git.exe。
   双击 `upload_gui.py`（或桌面快捷方式）会弹出图形界面，填 Token 即可；命令行则是：

```bash
set GITHUB_TOKEN=ghp_xxx
python gh_upload.py --repo maxwell-post-gui --public      # 首次，自动建库
python gh_upload.py --repo maxwell-post-gui -m "修某个 bug"  # 之后每次更新
```

   补充：PNG 更麻烦——驱动会**异步**加密，Python 刚写完读回是明文，几分钟后再读就成了
   密文，防不胜防。所以首图用 **SVG**（纯文本，不触发加密）；真机截图建议在
   GitHub 网页端直接上传，别走本地。

---

## 🤝 贡献

欢迎 Issue 和 PR。提交前请注意：

- 不要提交 `.aedt` / `.aedtresults` 等工程与结果文件（已在 `.gitignore` 中排除）
- 不要在公司/私有绝对路径上硬编码，用环境变量或相对路径
- 涉及几何修改的改动，请说明是否保持 Non-model

---

## 📄 License

[MIT](LICENSE) © 2026 joey

> 本项目是社区自发工具，与 Ansys 公司无隶属关系。
> Ansys、Maxwell、AEDT、Electronics Desktop 均为 Ansys, Inc. 的商标。
