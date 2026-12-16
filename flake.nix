{
  description = "写字机器人控制台 —— 跨平台 Python 上位机（tkinter + pyserial）";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem
      (system:
        let
          pkgs = import nixpkgs { inherit system; };
          python = pkgs.python312;
          pyPkgs = python.pkgs;

          # 带 tkinter + pyserial 的解释器
          pyEnv = python.withPackages (ps: [ ps.tkinter ps.pyserial ]);

          commonMeta = with pkgs.lib; {
            description = "写字机器人控制台（tkinter + pyserial，Grbl 风格 G-code）";
            license = licenses.mit;
            platforms = platforms.unix;   # Linux + macOS；Windows 直接用 run.bat / 运行.bat
          };

          # 稳妥入口：直接用带依赖的解释器跑仓库源码，不依赖打包流程
          runner = pkgs.writeShellApplication {
            name = "writing-robot";
            runtimeInputs = [ pyEnv ];
            text = ''
              exec python "${self}/app.py" "$@"
            '';
            meta = commonMeta // { mainProgram = "writing-robot"; };
          };
        in
        {
          packages.default = runner;

          # 正规 Python 包（可选）。若你的 nixpkgs 较旧、不认 pyproject 钩子，
          # 把 format/nativeBuildInputs/propagatedBuildInputs 换成注释里的写法即可：
          #   format = "pyproject";
          #   nativeBuildInputs = [ pyPkgs.pyproject-build-hook pyPkgs.setuptools ];
          #   propagatedBuildInputs = [ pyPkgs.pyserial pyPkgs.tkinter ];
          packages.writing-robot = pyPkgs.buildPythonApplication {
            pname = "writing-robot";
            version = "0.2.0";
            src = self;
            format = "pyproject";
            nativeBuildInputs = [ pyPkgs.pyproject-build-hook pyPkgs.setuptools ];
            propagatedBuildInputs = [ pyPkgs.pyserial pyPkgs.tkinter ];
            pythonImportsCheck = [ "app" "gcode" "gfont" "gui" "paths" "serial_ctl" ];
            meta = commonMeta // { mainProgram = "writing-robot"; };
          };

          apps.default = {
            type = "app";
            program = "${runner}/bin/writing-robot";
          };

          devShells.default = pkgs.mkShell {
            packages = [ pyEnv pkgs.nixfmt-rfc-style ];
            shellHook = ''
              echo "写字机器人控制台 · 开发环境"
              echo "  python app.py             启动图形界面"
              echo "  python selftest.py        自检（不碰串口）"
              echo "  python app.py --list-ports 列出串口"
              echo "  字体目录可用环境变量 WRITING_ROBOT_FONT_DIR 指定"
            '';
          };

          # 无串口、无显示器的沙箱里跑自检，确认打包后行为一致
          checks.default = pkgs.runCommand "writing-robot-selftest" { } ''
            cp -r ${self} src
            chmod -R u+w src
            cd src
            ${pyEnv}/bin/python selftest.py
            ${pyEnv}/bin/python app.py --info
            touch $out
          '';
        })
    // {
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
