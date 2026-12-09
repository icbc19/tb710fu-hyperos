"""平台中间层：Windows 和 macOS 的全部差异都在这里，界面（tui.py）和流程（app.py）只调用 Platform 的方法。

差异只有这些：
  - 运行时：runtime/<平台>/ 下各依赖的位置（环境检查按 kit/deps.json 下载），Windows 上 avbtool 要包里的 openssl；
  - 构建步骤怎么跑：macOS 用工具包的 Python + 原生工具链；Windows 用 Cygwin 的 Python + Cygwin 编译的
    e2fsprogs / erofs-utils（和它们同一套文件系统语义：符号链接、非法字符、长路径），路径要换成 /cygdrive/...；
  - 终端：打开 ANSI 转义序列（Windows 控制台默认关着）、逐键读取（termios / msvcrt）；
  - 9008 驱动：Windows 上 libusb 要 WinUSB（Zadig 换驱动），macOS 不需要驱动。
"""
import os, platform, subprocess, sys, time

KIT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL_PY = os.path.join(KIT, 'tools', 'tb710fu.py')
WRAPPERS = os.path.join(KIT, 'kit', 'toolchain', 'wrappers')


class Key:
    UP, DOWN, ENTER, ESC, BACKSPACE = 'UP', 'DOWN', 'ENTER', 'ESC', 'BACKSPACE'


class Platform:
    name = '?'
    plat_id = '?'
    launcher = '?'

    @property
    def rt(self):
        return os.path.join(KIT, 'runtime', self.plat_id)

    # ---- runtime
    def check_arch(self):
        """None when the kit's runtime runs on this machine, otherwise the reason."""
        return None

    def libusb(self):
        raise NotImplementedError

    def adb(self):
        raise NotImplementedError

    def prepare_env(self, env):
        """Environment for the tool run in this process (9008 commands) and its children (edl, avbtool)."""

    def build_command(self, argv, work, script=TOOL_PY):
        """(command, env) that runs `script argv` (default tb710fu.py) for a build step (pull, import, vendor, ...)."""
        raise NotImplementedError

    # ---- terminal
    def enable_terminal(self):
        """Make ANSI sequences and UTF-8 work in this console."""

    def raw_keys(self):
        """Context manager: single-key input without echo."""
        raise NotImplementedError

    def read_key(self, timeout):
        """One key (Key.* or a character), or None when `timeout` seconds pass without a key."""
        raise NotImplementedError

    def term_size(self):
        try:
            s = os.get_terminal_size()
            return max(s.columns, 60), max(s.lines, 20)
        except OSError:
            return 80, 24

    # ---- 9008 driver
    def edl_driver_problem(self):
        """('ok', None) when edl can open the connected 9008 device; ('wrong', how to fix) when the driver is not the
        one libusb needs; ('unknown', what to check by hand) when the driver could not be queried."""
        return 'ok', None

    def no_window_flags(self):
        return {}


class _PosixKeys:
    def __init__(self):
        self.fd = sys.stdin.fileno()
        self.old = None

    def __enter__(self):
        import termios, tty
        self.old = termios.tcgetattr(self.fd)
        tty.setcbreak(self.fd)
        return self

    def __exit__(self, *a):
        import termios
        if self.old is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old)


class MacPlatform(Platform):
    name = 'macOS'
    plat_id = 'macos-arm64'
    launcher = 'flash-mac.command'

    def check_arch(self):
        if platform.machine() != 'arm64':
            return '这个工具包只有 Apple 芯片（arm64）Mac 的运行时，Intel Mac 用不了。'
        return None

    def libusb(self):
        return os.path.join(self.rt, 'lib', 'libusb-1.0.dylib')

    def adb(self):
        return os.path.join(self.rt, 'platform-tools', 'adb')

    def java_home(self):
        return os.path.join(self.rt, 'jre', 'Contents', 'Home')

    def prepare_env(self, env):
        paths = [os.path.join(self.rt, 'toolchain', 'bin'), os.path.join(self.rt, 'bin'),
                 os.path.join(self.rt, 'build-tools'), os.path.join(self.rt, 'platform-tools'),
                 os.path.join(self.rt, '7zip'), os.path.join(WRAPPERS, 'posix'), os.path.join(self.java_home(), 'bin')]
        # only the kit's tools and the system's: never Homebrew / MacPorts, so every Mac builds with the same tools
        env['PATH'] = os.pathsep.join(paths + ['/usr/bin', '/bin', '/usr/sbin', '/sbin'])
        env['JAVA_HOME'] = self.java_home()
        env['TBKIT_RT'] = self.rt

    def build_command(self, argv, work, script=TOOL_PY):
        env = dict(os.environ)
        self.prepare_env(env)
        env['TB_WORK'] = work
        return [sys.executable, '-u', script, *argv], env

    def raw_keys(self):
        return _PosixKeys()

    def read_key(self, timeout):
        import select
        fd = sys.stdin.fileno()
        r, _, _ = select.select([fd], [], [], timeout)
        if not r:
            return None
        c = os.read(fd, 1)
        if c == b'\x1b':
            r, _, _ = select.select([fd], [], [], 0.05)
            if not r:
                return Key.ESC
            seq = os.read(fd, 2)
            return {b'[A': Key.UP, b'[B': Key.DOWN, b'OA': Key.UP, b'OB': Key.DOWN}.get(seq, None)
        if c in (b'\r', b'\n'):
            return Key.ENTER
        if c in (b'\x7f', b'\x08'):
            return Key.BACKSPACE
        if c == b'\x03':
            raise KeyboardInterrupt
        b = c
        while True:                                     # complete a UTF-8 sequence
            try:
                return b.decode('utf-8')
            except UnicodeDecodeError:
                if len(b) >= 4:
                    return None
                b += os.read(fd, 1)


class _WinKeys:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


ZADIG_STEPS = '''9008 的驱动不是 WinUSB（现在是：{drv}），edl 打不开设备。换驱动（每台电脑只要一次）：
  1. 平板保持在 9008，插着线；
  2. 运行 {zadig}（会要管理员权限）；
  3. 菜单 Options → 勾上 List All Devices；
  4. 下拉框选 USB ID 是 05C6 9008 的那一项（一般叫 QUSB__BULK 或 Qualcomm HS-USB QDLoader 9008）；
  5. 右边目标驱动选 WinUSB，点 Replace Driver（或 Install Driver），等它装完。
以后想换回高通驱动：设备管理器里卸载这个设备（勾选删除驱动），重新插线。'''


def cygpath(p):
    """C:\\a\\b -> /cygdrive/c/a/b (what the Cygwin programs expect)."""
    p = os.path.abspath(p)
    drive, rest = os.path.splitdrive(p)
    return '/cygdrive/' + drive[0].lower() + rest.replace('\\', '/')


def _has_drive(p):
    """True for Windows drive-letter paths (C:\\... or C:/...), never UNC \\\\server\\share paths."""
    drive, _ = os.path.splitdrive(p)
    return len(drive) == 2 and drive[1] == ':' and drive[0].isalpha()


def _win_arg(a):
    """Convert Windows paths (including --flag=C:\\... and relative work\\...) for Cygwin Python."""
    if a.startswith('--') and '=' in a:
        flag, val = a.split('=', 1)
        return f'{flag}={_win_arg(val)}'
    if os.path.isabs(a) and _has_drive(a):
        return cygpath(a)
    if a.startswith('\\') and not a.startswith('\\\\'):
        return cygpath(os.path.abspath(a))     # \ROM\x.zip = root of the current drive, not Cygwin's /
    if not a.startswith('-') and not a.startswith('\\\\') and '\\' in a:
        return a.replace('\\', '/')
    return a


class WindowsPlatform(Platform):
    name = 'Windows'
    plat_id = 'windows-x64'
    launcher = 'flash-windows.cmd'

    def check_arch(self):
        if platform.machine().lower() not in ('amd64', 'x86_64'):
            return '这个工具包只有 64 位 x86 Windows 的运行时（ARM 版 Windows 用不了）。'
        return None

    def libusb(self):
        return os.path.join(self.rt, 'python', 'Lib', 'site-packages', 'edlclient', 'Windows', 'libusb-1.0.dll')

    def adb(self):
        return os.path.join(self.rt, 'platform-tools', 'adb.exe')

    def prepare_env(self, env):
        ossl = os.path.join(self.rt, 'openssl')
        env['PATH'] = os.pathsep.join([ossl, os.path.join(self.rt, 'platform-tools'), env.get('PATH', '')])
        env.setdefault('OPENSSL_CONF', os.path.join(ossl, 'openssl.cnf'))     # avbtool signs with `openssl`
        env['TBKIT_RT'] = self.rt

    def build_command(self, argv, work, script=TOOL_PY):
        cyg = os.path.join(self.rt, 'cygwin')
        env = {k: v for k, v in os.environ.items() if k.upper() in ('SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'USERPROFILE',
                                                                       'COMPUTERNAME', 'USERNAME', 'NUMBER_OF_PROCESSORS')}
        env.update(PATH=os.pathsep.join([os.path.join(cyg, 'usr', 'local', 'bin'), os.path.join(cyg, 'bin'),
                                         os.path.join(env.get('SYSTEMROOT', r'C:\Windows'), 'System32')]),
                   TB_WORK=cygpath(work), HOME=cygpath(os.path.join(self.rt, 'home')), LANG='C.UTF-8',
                   PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PYTHONDONTWRITEBYTECODE='1', TBKIT_RT=self.rt)
        os.makedirs(os.path.join(self.rt, 'home'), exist_ok=True)
        args = [_win_arg(a) for a in argv]
        return [os.path.join(cyg, 'bin', 'python3.12.exe'), '-u', cygpath(script), *args], env

    def enable_terminal(self):
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.SetConsoleOutputCP(65001)
        k32.SetConsoleCP(65001)
        h = k32.GetStdHandle(-11)                                   # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if k32.GetConsoleMode(h, ctypes.byref(mode)):
            k32.SetConsoleMode(h, mode.value | 0x0004 | 0x0001)      # VIRTUAL_TERMINAL_PROCESSING | PROCESSED_OUTPUT

    def raw_keys(self):
        return _WinKeys()

    def read_key(self, timeout):
        import msvcrt
        end = time.monotonic() + timeout
        while not msvcrt.kbhit():
            if time.monotonic() >= end:
                return None
            time.sleep(0.03)
        c = msvcrt.getwch()
        if c in ('\x00', '\xe0'):
            return {'H': Key.UP, 'P': Key.DOWN}.get(msvcrt.getwch())
        if c == '\r':
            return Key.ENTER
        if c == '\x1b':
            return Key.ESC
        if c == '\x08':
            return Key.BACKSPACE
        if c == '\x03':
            raise KeyboardInterrupt
        return c

    def edl_driver_problem(self):
        ps = ("Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_05C6&PID_9008*' } | "
              "ForEach-Object { (Get-PnpDeviceProperty -InstanceId $_.InstanceId -KeyName DEVPKEY_Device_Service).Data }")
        manual = (f'没能查询 9008 设备的驱动（PowerShell：{{why}}）。请手动确认：设备管理器里 05C6:9008 那一项的驱动是 WinUSB；'
                  f'不是的话按下面换：\n\n' + ZADIG_STEPS.split('\n', 1)[1].format(zadig=os.path.join(self.rt, 'zadig', 'zadig-2.9.exe')))
        try:
            r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                               capture_output=True, text=True, timeout=60, **self.no_window_flags())
        except (OSError, subprocess.SubprocessError) as e:
            return 'unknown', manual.format(why=e)
        drv = [l.strip() for l in r.stdout.splitlines() if l.strip()]
        if r.returncode != 0:
            return 'unknown', manual.format(why=f'退出码 {r.returncode}')
        if not drv:
            return 'unknown', manual.format(why='没找到 05C6:9008 设备或它没有驱动')
        if any(d.lower() == 'winusb' for d in drv):
            return 'ok', None
        return 'wrong', ZADIG_STEPS.format(drv='、'.join(drv), zadig=os.path.join(self.rt, 'zadig', 'zadig-2.9.exe'))

    def no_window_flags(self):
        return {'creationflags': 0x08000000}                       # CREATE_NO_WINDOW


def current():
    s = platform.system()
    if s == 'Darwin':
        return MacPlatform()
    if s == 'Windows':
        return WindowsPlatform()
    raise SystemExit(f'这个工具包只支持 Windows 和 macOS（现在是 {s}）')
