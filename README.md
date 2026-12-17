# 写字机器人控制台（Python + tkinter，跨平台）

用 Python 复刻的写字机上位机。协议完全依照《USB抓包与控制协议逆向报告》还原，  
并**直接支持加载奎享的 `.gfont` 单线字体**写字。

支持 Windows / Linux / macOS；仓库自带 Nix flake，可用 NixOS 模块一键托管。

## 快速开始

### Windows

双击 `运行.bat`，或命令行：

```
"C:\Program Files\Python312\python.exe" app.py
```

> 必须用**系统 Python 3.12**（`C:\Program Files\Python312`），它自带 tkinter。  
> WorkBuddy 自带的 Python 3.13 没有 tkinter，界面打不开。

### Linux / macOS

```
pip install pyserial        # 另需系统自带 tkinter（Debian: apt install python3-tk）
./run.sh                    # 或 python3 app.py
```

Linux 上还要有串口权限：把用户加入 `dialout` 组  
（`sudo usermod -aG dialout "$USER"`，重新登录生效）。用 NixOS 模块可自动处理，见下文。

### 命令行（无界面，只读，不向机器发指令）

```
python app.py --info                      # 平台、配置文件、字体目录
python app.py --list-ports                # 列出串口
python app.py --probe /dev/ttyUSB0        # 探测串口是否被占用
python app.py --render 字体.gfont --text "你好" --out out.nc   # 离线生成 G-code
python selftest.py                        # 自检（纯标准库，不碰串口）
```

`--probe` 退出码：`0` 空闲 / `3` 被占用 / `4` 无权限 / `5` 不存在 / `6` 其它错误，  
方便在脚本里判断。

## Nix / NixOS 托管

仓库根目录的 `flake.nix` 提供：`packages`（可运行程序 + 正规 Python 包）、  
`devShells`（带 tkinter/pyserial 的开发环境）、`checks`（沙箱内自检）、  
`nixosModules.default`（系统级托管）。

```
nix run .                       # 直接启动（带 tkinter + pyserial 的解释器跑源码）
nix develop                     # 进入开发环境后 python app.py / python selftest.py
nix flake check                 # 沙箱里跑 selftest.py + --info
nix build .#writing-robot       # 构建正规 Python 包（可选）
```

NixOS 配置里引用（`flake.nix` 的 inputs 里加本仓库）：

```nix
{
  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    writing-robot.url = "path:/home/you/py-controller";   # 或 git 地址
  };
  outputs = { nixpkgs, writing-robot, ... }: {
    nixosConfigurations.myhost = nixpkgs.lib.nixosSystem {
      system = "x86_64-linux";
      modules = [
        writing-robot.nixosModules.default
        ({ ... }: {
          services.writing-robot = {
            enable = true;
            user = "yourUserName";              # 自动加入 dialout 组
            fontDir = "/home/you/fonts";        # 可选：导出 WRITING_ROBOT_FONT_DIR
          };
        })
      ];
    };
  };
}
```

模块做了什么：

| 选项                   | 作用                                                                        |
| -------------------- | ------------------------------------------------------------------------- |
| `enable`             | 安装程序到系统 PATH                                                              |
| `user`               | 该用户加入 `dialout` 组                                                         |
| `udevRules`（默认 true） | 给 CH340/CH341/CH9102、CP210x、FTDI 的 tty 设 `0660 dialout` + `uaccess`       |
| `fontDir`            | 设置会话变量 `WRITING_ROBOT_FONT_DIR`                                           |
| `package`            | 默认用 flake 的 `packages.default`，可换成 `self.packages.<system>.writing-robot` |

> 说明：本机（Windows）没有 Nix 环境，`flake.nix` **未在本机求值/构建过**，  
> 首次使用请先 `nix flake check`。若你的 nixpkgs 不认 `format = "pyproject"`，  
> 按文件内注释换成 `pyproject = true; build-system = [ ... ]; dependencies = [ ... ];`。

## 四个标签页

| 页        | 作用                                            |
| -------- | --------------------------------------------- |
| **手动控制** | X/Y 点动、抬笔/落笔、回原点、运动参数、单条 G-code 发送            |
| **写字**   | 输入文字 → 加载的 gfont 生成笔画 → 路径预览 → 发送 / 导出 G-code |
| **字体**   | 选择并加载 `.gfont`；可指定/记住字体目录；双击列表项快速加载           |
| **日志**   | 所有通信与错误记录                                     |

## 字体目录怎么找

按顺序取第一个存在的目录：

1. 环境变量 `WRITING_ROBOT_FONT_DIR`
2. 用户配置文件里的 `font_dir`（界面“字体”页点“选择目录”会写入）
3. 程序同级 `fonts/`
4. 用户数据目录（`~/.local/share/writing-robot/fonts` / `~/Library/Application Support/...` / `%LOCALAPPDATA%\writing-robot\fonts`）
5. 旧版 Windows 目录 `D:\Desktop\写字机器人相关文件\TTF转字体工具\成品字体备份`（存在才用）

配置文件：Linux `~/.config/writing-robot/config.json`、  
macOS `~/Library/Application Support/writing-robot/config.json`、  
Windows `%APPDATA%\writing-robot\config.json`。

## 安全设计（不影响你的正常写作）

1. **启动不连接串口**，只有点“连接”才打开。
2. **不抢占**：串口被任何程序占用时，连接直接失败，不会干扰正在使用它的程序。
3. **占用检测与具体软件无关**：不检查进程名，直接判断串口能否打开。  
   顶部“检测占用”按钮可随时探测，连接时也会自动判断。
   **本程序自己已经连着的端口不会被误判**：探测会短路返回“本程序已连接”，
   重复点“连接”也不会再报“被其他程序占用”。
4. **跨平台占用判定**：
   - Windows：`CreateFile` 本身独占，被占用时打开失败（拒绝访问 / 共享冲突）。
   - Linux/macOS：打开时加 `flock` 独占锁（pyserial `exclusive=True`），  
     别的进程已锁则 `EAGAIN/EBUSY` → 判“被占用”。
   - 同时区分 **无权限**（EACCES，Linux 不在 dialout 组）和 **端口不存在**  
     （先比对系统枚举的端口列表，不存在就不去打开它）。
5. **急停**只做“停止队列 + 抬笔”，不发软复位等有副作用的指令。
6. 发送前二次确认。

> 关于“检测占用”：端口存在且空闲时，它会短暂打开串口再关闭，可能让部分主板复位  
> （与正常连接同理）；端口被占用或不存在时不会打开，**不影响占用它的程序**。

## 协议要点（抓包实测）

| 项       | 值                                       |
| ------- | --------------------------------------- |
| 链路      | CH340 虚拟串口，115200 8N1（Windows 下是 COM3）  |
| 协议      | Grbl 风格 G-code，逐行 ASCII，行尾 `\n`         |
| 握手      | 一问一答，每条回 `ok\r\n`                       |
| 坐标      | 绝对坐标 G90，单位 mm                          |
| 抬笔 / 落笔 | `G1G90 Z0.0F10000`（zOff）/ `G1G90 Z6.0F10000`（zOn） |
| 写字速度    | `F8000`                                 |

> 抬/落笔的方向是按抓包统计定的，不是按字段名：76 条 `G0` 空移全部发生在 Z=0.0，
> 3810 条 `G1` 画线全部发生在 Z=6.0，而单笔顺序是"抬笔 → 空移 → 落笔 → 画线"。
> （初版把两者写反了，2026-12-17 更正。）

单笔流程：

```
抬笔 Z0.0 → G0 定位到起点 → 落笔 Z6.0 → 逐点 G1 → 抬笔 Z0.0
```

全篇：`G90` → [上述流程] × N 笔 → `G90G0 X0Y0.` 回原点。

## 关于 gfont 加载

关键发现：**v5 gfont 只有元数据 body 是 TEA 加密的，字形 ZIP 是明文**，  
所以直接读 ZIP 即可加载，不需要解密。

已实测：`李飞-俊杰手写体_v5.gfont` → v5 / 7115 个字形全部解析成功。

**兼容性（实测奎享自带的 388 个字体）**：385 个可直接加载，覆盖 v1 / v5 / v6 / v7。
解析器分两级：

1. 按头部结构定位字形 ZIP（快路径）；
2. 结构对不上时回退为“整个文件当带前缀的 ZIP 读”——奎享个别 v6 字体偏移 4 处是
   明文 creator 字符串而非 body 长度，靠这一步救回。

码点以**字形数据内嵌的 codepoint 字段**为准，不依赖 ZIP 条目名
（多数字体条目名是十进制码点，个别自带字体条目名直接是字符本身）。

剩余 3 个无法加载：`zrj_kvenjoy_zrj`、`静舒_kvenjoy_李` 没有 ZIP 结尾记录（文件不完整）；
`蟑爬体_kvenjoy_蟑先生` 的中央目录字节是 `b5b44a03` 而非 `504b0102`，字形区被加密/混淆。
这三者在 `我的字体/奎享的垃圾字体备份/` 里有同样大小的副本，判断为本来就坏的文件。

字形二进制格式：

```
uint16 BE  codepoint
int32  BE  coord_count (= 点数 × 2)
float32 BE[coord_count]   x,y,x,y...
int32  BE  command_count
byte[command_count]       0 = moveTo（起新笔）, 1 = lineTo（连线）
```

## 文件说明

| 文件                     | 作用                                              |
| ---------------------- | ----------------------------------------------- |
| `app.py`               | 入口：命令行工具 + 无参数时启动界面                             |
| `gui.py`               | tkinter 界面                                      |
| `gcode.py`             | G-code 协议层：指令拼装、笔画离散、笔画→G-code                  |
| `gfont.py`             | gfont 容器解析、字形解析、文字排版                            |
| `serial_ctl.py`        | 串口后台线程、ok 握手、急停、端口扫描、占用/权限/缺失判定                 |
| `paths.py`             | 跨平台路径与用户配置                                      |
| `selftest.py`          | 无依赖自检                                           |
| `flake.nix` / `.envrc` | Nix 托管（packages / devShell / checks / NixOS 模块） |
| `pyproject.toml`       | Python 打包元数据（console script: `writing-robot`）   |
| `运行.bat` / `run.sh`    | Windows / POSIX 一键启动                            |

## 排版参数怎么调（页面自动排版）

写字页不再手动填"行间距/字高"，改成给页面尺寸和总行数，行距与字高自动算：

| 参数 | 含义 | 默认 |
| --- | --- | --- |
| 页面原点 X / Y | 页面左上角在机器坐标系的位置 | 50 / 128（抓包实测范围 X 50–85、Y 128–155） |
| 页面宽 / 高 mm | 可用纸面尺寸 | 35 / 27 |
| 页边距 mm | 四周留白 | 0 |
| 总行数 | 每页平分成几行（也是分页依据） | 2 |
| 字高占行距比例 | 字高 = 行距 × 该比例 | 0.75 |
| 字间距 mm | 相邻字间距 | 1.0 |
| 离散步长 | 0 = 不细分；>0 按间距把线段离散（抓包约 0.082mm） | 0 |

计算规则：`行距 = (页高 - 2×边距) / 行数`，`字高 = 行距 × 比例`；
一行放不下时**自动换行**，预览里虚线框是页面范围、浅灰线是每行行底。

## 多页书写（长文本 → 一页页预览 / 书写）

输入框里可以直接贴一整段文字，程序按「总行数」自动切成多页。

**流程**

1. 贴入文字 → 点「生成预览」：程序分页并生成全部页的 G-code，预览停在第 1 页
2. 用「◀ 上一页 / 下一页 ▶」逐页查看预览（只读，不发指令）
3. 点「开始书写」：**不弹确认框**，直接写第 1 页；预览自动跳到正在写的那页
4. 一页写完后程序**停下来**，提示"第 N 页已写完，请手动换纸/翻页"，
   此时「继续书写下一页」按钮变为可用
5. 你手动换好纸 → 点「继续书写下一页」→ 才写下一页
6. 最后一页写完提示"全部 N 页书写完成"

**安全设计**

- 书写期间「开始书写」和翻页按钮全部禁用，避免中途乱点
- 每页都以抬笔开始、以抬笔 + 回原点结束，换纸时笔是抬起的
- 书写出错（超时 / 设备报错）会**整批停下**，不会自动接着写下一页
- 急停或断开串口同样会中止整批，提示重新点「开始书写」
- 只有「继续书写下一页」这一个入口能推进到下一页 —— 没有任何自动翻页

> 「导出 G-code」导出**全部页**到一个文件，页与页之间用 `; ===== 第 N / M 页 =====` 注释分隔。

## 多字体混排（模仿手写字体变化）

字体页可以同时加载多套 gfont：

- 左侧目录列表 **Ctrl/Shift 多选** → 点「加载选中（追加到混排）」；或「浏览文件...」多选；双击单条=追加
- 右侧是已加载的混排列表，可**移除 / 清空 / 上移 / 下移**调整顺序
- 写字页「字体混用」三种模式：**轮换**（相邻字必用不同字体）、**随机**（可设种子复现）、**仅用第一个**
- 某套字体缺字时自动回退到有该字的字体；所有字体都缺才提示缺字

> 混排时每个字按**各自字体**的包围盒归一化到同一字高，所以不同字体大小一致；
> 若某套字体包围盒异常（含离谱的笔画），该字会显得偏大或偏小。

## 已知限制

- 字间距按固定步进排版（未使用字形自身宽度），中文等宽场景下观感正常，
  英文混排可能略松。
- 未实现笔画顺序优化（按字体原始笔顺输出）。
- 仅支持 gfont（v1 / v5 / v6 / v7）；TTF 需先用 `TTF转字体工具` 转成 gfont。
- Linux/macOS 上，若别的程序**没有**加独占锁就打开串口，本程序探测不出“被占用”，
  两个进程可能同时读写同一 tty —— 这是 POSIX tty 的固有行为，不是本程序的判定遗漏。
