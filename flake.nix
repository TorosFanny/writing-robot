{
  description = "写字机器人控制台 —— 跨平台 Python 上位机（tkinter + pyserial）";

  inputs = {
    # 本机（NixOS）可达的 nixpkgs 镜像，走 git 协议 + 浅克隆，避免 GitHub
    # tarball 在部分网络环境下下载缓慢/截断导致 `nix flake` 卡死。
    # 版本号由 flake.lock 固定，可复现。
    #
    # 在能正常访问 GitHub 的其它机器上，可把上面一行改成：
    #   nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    # 然后执行 `nix flake update` 重新生成锁文件即可。
    nixpkgs.url = "git://istoreos/nixpkgs?ref=nixos-unstable&shallow=1";
  };

  outputs = { self, nixpkgs }:
    let
      # 固定支持的系统列表（不再依赖 flake-utils，减少一个外部输入）
      systems = [ "x86_64-linux" "aarch64-linux" "x86_64-darwin" "aarch64-darwin" ];

      commonMeta = with nixpkgs.lib; {
        description = "写字机器人控制台（tkinter + pyserial，Grbl 风格 G-code）";
        license = licenses.mit;
        platforms = platforms.unix;   # Linux + macOS；Windows 直接用 run.bat / 运行.bat
      };

      # 单个 system 的输出集合
      perSystem = system:
        let
          pkgs = import nixpkgs { inherit system; };
          python = pkgs.python312;
          pyPkgs = python.pkgs;

          # 带 tkinter + pyserial 的解释器
          pyEnv = python.withPackages (ps: [ ps.tkinter ps.pyserial ]);

          # 稳妥入口：直接用带依赖的解释器跑仓库源码，不依赖打包流程
          runner = pkgs.writeShellApplication {
            name = "writing-robot";
            runtimeInputs = [ pyEnv ];
            text = ''
              exec python "${self}/app.py" "$@"
            '';
            meta = commonMeta // { mainProgram = "writing-robot"; };
          };

          # 正规 Python 包：pyproject(setuptools) 构建，源码即 flake 仓库
          app = pyPkgs.buildPythonApplication {
            pname = "writing-robot";
            version = "0.2.0";
            src = self;
            pyproject = true;                # 新版 nixpkgs：替代已移除的 pyproject-build-hook
            build-system = [ pyPkgs.setuptools ];
            dependencies = [ pyPkgs.pyserial pyPkgs.tkinter ];
            pythonImportsCheck = [ "app" "gcode" "gfont" "paths" "serial_ctl" ];
            meta = commonMeta // { mainProgram = "writing-robot"; };
          };

          selftestCheck = pkgs.runCommand "writing-robot-selftest" { } ''
            cp -r ${self} src
            chmod -R u+w src
            cd src
            ${pyEnv}/bin/python selftest.py
            ${pyEnv}/bin/python app.py --info
            touch $out
          '';
        in
        {
          packages = {
            default = runner;
            writing-robot = app;
          };

          apps.default = {
            type = "app";
            program = "${runner}/bin/writing-robot";
            meta = commonMeta // { mainProgram = "writing-robot"; };
          };

          devShells.default = pkgs.mkShell {
            packages = [ pyEnv pkgs.nixfmt ];
            shellHook = ''
              echo "写字机器人控制台 · 开发环境"
              echo "  python app.py             启动图形界面"
              echo "  python selftest.py        自检（不碰串口）"
              echo "  python app.py --list-ports 列出串口"
              echo "  字体目录可用环境变量 WRITING_ROBOT_FONT_DIR 指定"
            '';
          };

          checks.default = selftestCheck;
        };

      # 把 perSystem 结果按输出类别转置成 flake 要求的 packages.<system>.* 形状
      systemAttrs = nixpkgs.lib.genAttrs systems perSystem;
      fold = key: nixpkgs.lib.genAttrs systems (system: systemAttrs.${system}.${key});
    in
    {
      packages = fold "packages";
      apps = fold "apps";
      devShells = fold "devShells";
      checks = fold "checks";

      # NixOS 模块：一行 enable 即完成安装 + 串口权限（udev + dialout 组）
      nixosModules.default = { config, lib, pkgs, ... }:
        let
          cfg = config.services.writing-robot;
          system = pkgs.stdenv.hostPlatform.system;
        in
        {
          options.services.writing-robot = {
            enable = lib.mkEnableOption "写字机器人控制台（tkinter 上位机）";

            package = lib.mkOption {
              type = lib.types.package;
              default = self.packages.${system}.default;
              defaultText = lib.literalExpression "self.packages.\${system}.default";
              description = "要安装的写字机控制软件包。";
            };

            user = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "需要访问串口的用户名；设置后自动加入 dialout 组。";
            };

            fontDir = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "gfont 字体目录；设置后导出 WRITING_ROBOT_FONT_DIR。";
            };

            udevRules = lib.mkOption {
              type = lib.types.bool;
              default = true;
              description = "是否安装 CH340/CH9102/CP210x/FTDI 的 udev 规则。";
            };
          };

          config = lib.mkIf cfg.enable {
            environment.systemPackages = [ cfg.package ];

            # udev 规则里要用到该组，确保存在
            users.groups.dialout = { };

            users.users = lib.mkIf (cfg.user != null) {
              "${cfg.user}".extraGroups = [ "dialout" ];
            };

            services.udev.extraRules = lib.mkIf cfg.udevRules ''
              # 写字机常用 USB 转串口芯片：CH340/CH341/CH9102(1a86)、CP210x(10c4)、FTDI(0403)
              SUBSYSTEM=="tty", ATTRS{idVendor}=="1a86", MODE="0660", GROUP="dialout", TAG+="uaccess"
              SUBSYSTEM=="tty", ATTRS{idVendor}=="10c4", MODE="0660", GROUP="dialout", TAG+="uaccess"
              SUBSYSTEM=="tty", ATTRS{idVendor}=="0403", MODE="0660", GROUP="dialout", TAG+="uaccess"
            '';

            environment.sessionVariables = lib.mkIf (cfg.fontDir != null) {
              WRITING_ROBOT_FONT_DIR = toString cfg.fontDir;
            };
          };
        };

      overlays.default = final: _prev: {
        writing-robot = self.packages.${final.stdenv.hostPlatform.system}.default;
      };
    };
}
