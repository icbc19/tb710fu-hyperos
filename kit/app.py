"""流程层：环境检查、下载、构建、进 9008、刷入。和平台无关，平台差异全部经 platform_layer.Platform。

真正干活的是本仓库的 tools/tb710fu.py：9008 的命令（check、backup、flash、restore…）在本进程里运行，
构建步骤（pull、import、vendor、framework、bootchain、package）经 Platform.build_command 运行
（macOS 原生；Windows 在 Cygwin 里）。这里只改一处它的行为：刷机包不再绑定构建时那台平板的芯片序列号，
改为核对型号（9008 里的 HWID + OEM 公钥哈希 = 刷机包记录的 TB710FU），见 model_only()。
其余检查（当前槽、回滚索引、这台平板自己的完整备份、实时分区表、读回）照旧由 tb710fu.py 做。
"""
import datetime, glob, json, os, shlex, subprocess, sys, time

import platform_layer
from platform_layer import KIT, Key
from device import Device, MODEL
from tui import Screen

TOOL = KIT                      # the repository itself: tools/tb710fu.py
WORK = os.path.join(KIT, 'work')
EDL_LABEL = 'edlclient-kit'     # $EDL without a path separator: sources.edl_bin() hands it back unchanged

P = platform_layer.current()
SCREEN = Screen(P)
DEV = None
LOG = None
FRESH_9008 = False              # 9008 entered while the kit watched: Sahara has not run yet, the chip info will print


# ---------------------------------------------------------------- environment

def setup():
    global DEV
    why = P.check_arch()
    if why:
        raise SystemExit(why)
    if '!' in KIT:
        # Java reads "!" in a jar's path as the jar-entry separator: apktool (camera patch) cannot load itself
        raise SystemExit(f'工具包所在的路径里有“!”（{KIT}）：Java 处理不了这种路径，构建会出错。'
                         '把整个文件夹移到不含“!”的路径（例如 D:\\TB710FU 或 ~/TB710FU）再运行。')
    for v in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONSTARTUP'):
        os.environ.pop(v, None)
    os.environ['PYTHONUTF8'] = '1'
    os.environ['PYTHONIOENCODING'] = 'utf-8'
    os.environ['TB_WORK'] = WORK
    os.environ['TBKIT_LIBUSB'] = P.libusb()
    P.prepare_env(os.environ)
    # Python children (edl via the tool's edl_launch.py, avbtool) load kit/pyhook/sitecustomize.py
    os.environ['PYTHONPATH'] = os.path.join(KIT, 'kit', 'pyhook')
    os.environ['PYTHONNOUSERSITE'] = '1'
    os.environ['PYTHONWARNINGS'] = 'ignore::SyntaxWarning'
    os.environ['EDL'] = EDL_LABEL
    sys.path.insert(0, os.path.join(TOOL, 'tools'))
    from tb import sources
    sources.edl_python = lambda _edl: sys.executable
    sources.edl_commit = lambda _edl: edl_commit()
    real_run = subprocess.run

    def run(cmd, *a, **k):
        if isinstance(cmd, (list, tuple)) and cmd[:3] == ['git', '-C', TOOL] and 'describe' in cmd \
                and not os.path.isdir(os.path.join(TOOL, '.git')) and os.path.isfile(os.path.join(TOOL, 'COMMIT')):
            # a release has no .git: report the commit it was built from
            with open(os.path.join(TOOL, 'COMMIT'), encoding='utf-8') as f:
                rev = f.read().strip()[:7] + '（工具包）'
            return subprocess.CompletedProcess(cmd, 0, rev + '\n' if k.get('text') else (rev + '\n').encode(), '')
        return real_run(cmd, *a, **k)

    subprocess.run = run
    model_only()
    DEV = Device(P)


def version():
    try:
        with open(os.path.join(KIT, 'kit', 'VERSION'), encoding='utf-8') as f:
            return 'v' + f.read().strip()
    except OSError:
        return '开发版'


def edl_commit():
    for f in glob.glob(os.path.join(os.path.dirname(os.__file__), '**', 'edlclient-*.dist-info', 'direct_url.json'),
                       recursive=True):
        try:
            with open(f, encoding='utf-8') as fh:
                return json.load(fh).get('vcs_info', {}).get('commit_id')
        except (OSError, ValueError):
            return None
    return None


def model_only():
    """flash：刷机包只核对型号，不再要求是构建时那台平板（芯片序列号）。

    tb710fu.py 连上 9008 之后调用 flash.run(src, 刷机包, …)；run / run_system 载入刷机包后用 manifest 里构建时那台平板的
    芯片序列号做 precheck、找备份和刷入记录。这里在 flash.run 入口记下这次连上的平板，载入刷机包时先核对型号：
    9008 里的 HWID 和 OEM 公钥哈希必须等于刷机包记录的值（= 联想 TB710FU），然后把这份载入的 manifest 的芯片序列号
    换成这台平板自己的。工具原有的 precheck（序列号、当前槽）、回滚索引、这台平板的完整备份、分区表、读回都照旧。
    当前槽仍须和刷机包一致（参考平板是 A 槽）：run 在载入后就按刷机包的槽定下要写的分区。
    """
    from tb import check, flash
    from tb.sources import SourceError
    conn = {}
    real_run, real_load = flash.run, flash.load_package

    def run(src, *a, **k):
        conn['src'] = src
        try:
            return real_run(src, *a, **k)
        finally:
            conn.pop('src', None)

    def load_package(pkg):
        m = real_load(pkg)
        src = conn.get('src')
        if src is None:                         # offline (menu v): nothing to compare with
            return m
        s = src.sahara or {}
        if not (s.get('hwid') and s.get('pk_hash') and s.get('chip_serial')):
            raise SourceError('这次 edl 没打印芯片信息（firehose 已经在跑），认不出型号：'
                              '拔线，长按电源 15–20 秒关机，重新进 9008 再试')
        dev = m['device']
        want = (dev.get('hwid'), dev.get('pk_hash'))
        if want != (check.REF_HWID, check.REF_PK_HASH):
            raise SourceError(f'刷机包记录的型号信息不是 {MODEL}（HWID {want[0]}）：这个刷机包不能用')
        if (s['hwid'], s['pk_hash']) != want:
            raise SourceError(f'型号不对：这台设备的 HWID {s["hwid"]}、OEM 公钥哈希 {s["pk_hash"][:16]}…，'
                              f'刷机包是给 {MODEL}（HWID {want[0]}）做的：不能刷')
        if s['chip_serial'] != dev.get('chip_serial'):
            print(f'型号一致（{MODEL}）。刷机包是在另一台平板上构建的，按这台平板（芯片 {short(s["chip_serial"])}）的备份和记录继续')
            dev['chip_serial'] = s['chip_serial']
        return m

    flash.run = run
    flash.load_package = load_package


class Tee:
    def __init__(self, stream, log):
        self.stream, self.log = stream, log

    def write(self, s):
        self.stream.write(s)
        self.log.write(s)
        self.log.flush()
        return len(s)

    def flush(self):
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def log(msg):
    LOG.write(f'[{datetime.datetime.now():%H:%M:%S}] {msg}\n')
    LOG.flush()


# ---------------------------------------------------------------- package / status

def package_dir():
    """The newest package in work/out (built here, or shipped), or None."""
    c = glob.glob(os.path.join(WORK, 'out', '*', 'manifest.json'))
    return os.path.dirname(max(c, key=os.path.getmtime)) if c else None


def manifest(pkg):
    if not pkg:
        return None
    with open(os.path.join(pkg, 'manifest.json'), encoding='utf-8') as f:
        return json.load(f)


def short(s):
    s = str(s or '')
    return s if len(s) <= 6 else f'{s[:3]}…{s[-3:]}'


STATE_TEXT = {
    'none': ('○ 没检测到平板', 'grey'),
    'android': ('● 安卓', 'green'),
    'unauthorized': ('● 安卓：USB 调试还没授权（在平板上点“允许”）', 'yellow'),
    'offline': ('● 安卓：adb 连接异常，重插 USB 线', 'yellow'),
    '9008': ('● 9008 模式（屏幕黑着是正常的，不是坏了）', 'cyan'),
    '900e': ('● 900E 崩溃转储模式：拔线，长按电源 15–20 秒关机', 'red'),
    'several': ('● 接了不止一台设备：只接这一台平板', 'red'),
    'usb-error': ('● 检查不了 USB 设备', 'red'),
}


def state_line(st):
    text, color = STATE_TEXT.get(st.kind, (st.kind, None))
    if st.kind == 'android':
        if st.model == MODEL:
            text += f'（{MODEL}，芯片 {short(st.soc_serial)}）——需要 9008 时工具会让它自动进入'
        else:
            text, color = f'● 安卓，型号 {st.model or "认不出"}：不是 {MODEL}，这个工具包不能用', 'red'
    elif st.kind in ('several', 'usb-error') and st.detail:
        text += f'（{st.detail}）'
    return text, color


def header(st):
    pkg = package_dir()
    m = manifest(pkg)
    rows = [(f'平板：{state_line(st)[0]}', state_line(st)[1], True)]
    env = env_summary()
    rows.append((f'环境：{env[0]}', env[1], False))
    if m:
        rows.append((f'刷机包：澎湃 OS {m["inputs"]["xiaomi"].get("version")}（{os.path.basename(pkg)}），'
                     f'只核对型号 {MODEL}', None, False))
    else:
        rows.append(('刷机包：还没有（环境检查 → 下载小米官方包 → 备份 → 构建）', 'yellow', False))
    recs = []
    for f in sorted(glob.glob(os.path.join(WORK, 'flash', '*.json'))):
        try:
            with open(f, encoding='utf-8') as fh:
                r = json.load(fh)
            recs.append(f'{short(os.path.basename(f)[:-5])}：{r.get("stage")}，{r.get("version")}，'
                        f'{"带" if r.get("find") else "不带"}查找设备')
        except (OSError, ValueError):
            pass
    rows.append(('刷入记录：' + ('；'.join(recs) or '无'), 'grey', False))
    bk = sorted(os.path.basename(d) for d in glob.glob(os.path.join(WORK, 'backup', '*')) if os.path.isdir(d))
    rows.append(('完整备份：' + ('、'.join(short(b.split('-')[0]) + b[len(b.split('-')[0]):] for b in bk) or '无（写入前先做菜单 b）'),
                 'grey', False))
    return rows


# ---------------------------------------------------------------- 9008

MANUAL = ('平板关机（或拔线后长按电源键 15–20 秒），按住音量+，插上 USB 线（只按音量+，不用按电源键）。\n'
          '也可以让平板开机进安卓、打开 USB 调试：工具会自动让它进 9008。')
BLACK = '平板现在在 9008 模式：屏幕是黑的，这是正常的，不是坏了。不要拔线、不要按电源键，工具接下来会和它通信。'


def ensure_9008():
    """Bring the tablet into a fresh 9008. True when it is there (and the Windows driver is right)."""
    global FRESH_9008
    st = DEV.probe()
    if st.kind == '9008' and not FRESH_9008:
        r = SCREEN.message('平板已经在 9008', [
            ('平板已经在 9008 里，但不是这次刚进的：上一次的 9008 会话可能还在，芯片信息不会再打印，工具会认不出平板。', 'yellow', True),
            ('', None, False),
            ('拔掉 USB 线，长按电源键 15–20 秒让它关机，然后重新进：', None, False),
            (MANUAL, None, False)], footer='回车：等平板重新连接   Esc：返回')
        if r != Key.ENTER:
            return False
        if not SCREEN.wait('等待拔线', lambda: [('拔掉 USB 线，长按电源键 15–20 秒关机 …', None, True)],
                           'Esc 取消', lambda: DEV.probe().kind != '9008'):
            return False
        st = DEV.probe()
    if st.kind != '9008':
        st = wait_for_tablet()
        if st is None:
            return False
    FRESH_9008 = True
    while True:
        state, text = P.edl_driver_problem()
        if state == 'ok':
            break
        if state == 'wrong':
            r = SCREEN.message('换 9008 驱动', [(text, 'yellow', False)], footer='换好后按回车重新检查   Esc：返回')
            if r != Key.ENTER:
                return False
            continue
        r = SCREEN.message('查不了 9008 驱动', [(text, 'yellow', False)],
                           footer='回车：重新检查   c：已确认是 WinUSB，继续   Esc：返回', keys=(Key.ENTER, 'c', Key.ESC))
        if r == 'c':
            break
        if r != Key.ENTER:
            return False
    r = SCREEN.message('已进入 9008', [('✅ 平板已进入 9008 模式', 'green', True), ('', None, False), (BLACK, None, False)],
                       footer='回车：开始   Esc：返回（平板留在 9008）')
    return r == Key.ENTER


def wait_for_tablet():
    """Until the tablet is in 9008: from Android via adb reboot edl, or by the keys. Returns the 9008 State or None.

    A 9008 device that an automatic entry has already refused (its USB serial is not the chip Android reported)
    is not accepted afterwards either: it has to be unplugged first."""
    note = {'msg': None}
    refused = set()                                     # USB serials of 9008 devices refused in this wait
    while True:
        cur = {}

        def done():
            st = DEV.probe()
            cur['st'] = st
            if st.kind == '9008':
                return None if st.usb_sn and st.usb_sn in refused else st
            if st.kind == 'android' and st.model == MODEL:
                return st
            if st.kind == 'none':
                refused.clear()                         # unplugged: a new connection is judged afresh
            return None

        def lines():
            st = cur.get('st')
            out = [('等待平板进入 9008', None, True), ('', None, False), (MANUAL, None, False), ('', None, False)]
            if st:
                out.append((f'现在：{state_line(st)[0]}', state_line(st)[1], False))
            if st and st.kind == '900e':
                out.append(('900E 不是 9008：拔线，长按电源 15–20 秒关机，再按住音量+插线。', 'red', False))
            if st and st.kind == '9008' and st.usb_sn in refused:
                out.append(('这台 9008 设备和刚才的安卓不是同一颗芯片，不会用它：拔线后再接这台平板。', 'red', False))
            if st and st.kind == 'android' and st.model and st.model != MODEL:
                out.append((f'检测到的安卓型号是 {st.model}，不是 {MODEL}：不会让它进 9008。', 'red', False))
            if note['msg']:
                out.append((note['msg'], 'red', False))
            return out

        st = SCREEN.wait('进入 9008', lines, 'Esc 取消', done)
        if st is None:
            return None
        if st.kind == '9008':
            log(f'9008 detected (keys), SN {st.usb_sn}')
            return st
        r = SCREEN.message('从安卓进入 9008', [
            (f'检测到安卓：{MODEL}（芯片 {short(st.soc_serial)}）', 'green', True), ('', None, False),
            ('工具会发送 adb reboot edl 让平板重启进 9008（和 ArmadaOS Freedom 安装器一样，不需要 root）。', None, False),
            ('平板会黑屏，这是正常的。安卓里没保存的东西先保存。', None, False)],
            footer='回车：进入 9008   Esc：返回')
        if r != Key.ENTER:
            return None
        log(f'adb reboot edl (soc {st.soc_serial})')
        tick = {'left': None}
        result = {}

        def go():
            result['r'] = DEV.reboot_edl(st, on_tick=lambda s: tick.update(left=s))

        import threading
        th = threading.Thread(target=go, daemon=True)
        th.start()
        SCREEN.wait('进入 9008', lambda: [
            ('已发送 adb reboot edl，等待平板进入 9008 …', None, True), ('', None, False),
            ('平板正在重启，屏幕会变黑：这是正常的，不要拔线。', None, False),
            (f'剩余 {tick["left"]} 秒' if tick['left'] is not None else '', 'grey', False)],
            '请稍候', lambda: not th.is_alive())
        th.join()
        ok, val, bad_sn = result['r']
        if ok:
            log(f'9008 detected (adb), SN {val.usb_sn}')
            return val
        if bad_sn:
            refused.add(bad_sn)
        log(f'adb route failed: {val}')
        note['msg'] = f'自动进入 9008 没成功：{val}。请用按键进入。'


# ---------------------------------------------------------------- actions

def ensure_nofind(pkg):
    img, patch = os.path.join(pkg, 'super_nofind.img'), os.path.join(pkg, 'super_nofind.patch')
    if os.path.isfile(img) or not os.path.isfile(patch):
        return True
    import shutil
    import superpatch
    need = superpatch.header(patch)['target']['bytes']
    free = shutil.disk_usage(pkg).free
    print(f'\n刷机包里的 super_nofind.img 是用补丁存的，先从 super_find.img 还原（{need / 2**30:.1f} GiB，约 1 分钟）')
    if free < need + (12 << 30):
        print(f'✗ 磁盘只剩 {free / 2**30:.1f} GiB：还原要 {need / 2**30:.1f} GiB，刷机读回还要约 11 GiB，先腾出空间')
        return False
    try:
        superpatch.apply(os.path.join(pkg, 'super_find.img'), patch, img)
    except (OSError, ValueError) as e:
        print(f'✗ {e}')
        return False
    print('还原完成，sha256 和记录一致')
    return True


def verify(pkg):
    from tb import backup as backup_mod, flash, stock
    from tb.sources import SourceError
    ok = ensure_nofind(pkg)
    if ok:
        try:
            flash.load_package(pkg)
            print('刷机包：全部文件和 manifest 一致')
        except SourceError as e:
            print(f'✗ {e}')
            ok = False
    img = os.path.join(WORK, 'stock', '1.5.04.495', 'image')
    if os.path.isdir(img):
        if stock.verify_files(img):
            print('联想官方 495：全部文件和记录一致')
        else:
            print('✗ 联想官方 495 有文件不一致')
            ok = False
    for d in sorted(glob.glob(os.path.join(WORK, 'backup', '*'))):
        if os.path.isdir(d):
            try:
                backup_mod.load(d)
                print('  一致')
            except SourceError as e:
                print(f'  ✗ {e}')
                ok = False
    print('\n✅ 全部一致' if ok else '\n✗ 有文件不一致：不要用这个工具包刷机，重新从归档复制')


def tool(argv):
    global FRESH_9008
    import tb710fu
    print(f'\n$ tb710fu.py {" ".join(shlex.quote(a) for a in argv)}\n', flush=True)
    sys.argv = ['tb710fu.py', *argv]
    try:
        rc = tb710fu.main()
    except SystemExit as e:
        rc = e.code
    except KeyboardInterrupt:
        print('\n已中断')
        rc = 130
    FRESH_9008 = False                  # the edl session has run: the next one needs a fresh 9008
    print(f'\n（tb710fu.py 结束，退出码 {rc}）')
    return rc


def _split_win_args(line):
    """Split a Windows command line without treating backslashes as escapes; handles "a b" and --flag="a b".

    Only double quotes group, as in cmd.exe: a single quote is an ordinary character (C:\\Users\\O'Brien\\abl.elf)."""
    out, cur, quote, tok = [], [], False, False
    for ch in line:
        if quote:
            if ch == '"':
                quote = False
            else:
                cur.append(ch)
        elif ch == '"':
            quote, tok = True, True
        elif ch.isspace():
            if tok:
                out.append(''.join(cur))
                cur, tok = [], False
        else:
            cur.append(ch)
            tok = True
    if quote:
        raise ValueError('引号没闭合')
    if tok:
        out.append(''.join(cur))
    return out


def _pull_needs_backup(argv):
    """True when `pull` in menu `a` would invoke do_backup() (which requires 9008/edl outside Cygwin)."""
    if '-h' in argv or '--help' in argv:
        return False
    # same order as cmd_pull(): --package, then --backup, then --new-backup / the latest complete backup
    if any(a in ('--package', '--backup') or a.startswith(('--package=', '--backup=')) for a in argv[1:]):
        return False
    if '--new-backup' in argv:
        return True
    return not any(_backup_complete(p) for p in glob.glob(os.path.join(WORK, 'backup', '*', 'backup.json')))


def _backup_complete(path):
    """Same test as backup.latest(): an interrupted backup keeps backup.json with complete=False and is not used."""
    try:
        with open(path, encoding='utf-8') as f:
            return bool(json.load(f).get('complete'))
    except (OSError, ValueError, AttributeError):
        return False


def run_build_cmd(argv):
    """Run a build-side tb710fu.py subcommand in the platform build environment (Cygwin on Windows)."""
    cmd, env = P.build_command(argv, WORK)
    log(f'build cmd: {argv}')
    print(f'\n$ tb710fu.py {" ".join(shlex.quote(a) for a in argv)}\n', flush=True)
    if argv[0] == 'pull' and any(a == '--package' or a.startswith('--package=') for a in argv[1:]):
        group = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
        try:
            p = subprocess.Popen(cmd, env=env, cwd=KIT, **group)
        except OSError as e:
            print(f'✗ 启动失败：{e}')
            return 127
        try:
            rc = p.wait()
        except BaseException:
            stop_tree(p)
            raise
    else:
        rc = stream(cmd, env)
    print(f'\n（tb710fu.py 结束，退出码 {rc}）')
    return rc


def usb_test():
    """Only the 9008 part of `doctor --usb` (the download checks of doctor are the kit's own environment check)."""
    global FRESH_9008
    from tb import doctor
    r = doctor.Report()
    doctor.usb_practice(r)
    FRESH_9008 = False
    print('\n✅ USB / 9008 正常' if r.bad == 0 else '\n✗ USB / 9008 没通过：按上面的提示处理')


# ---------------------------------------------------------------- environment check / download / build

def env_items():
    import envcheck
    return envcheck.load(P.plat_id)


def env_summary():
    import envcheck
    st = envcheck.status(P.rt, env_items())
    missing = [it['id'] for it, s in st if s != 'ok']
    if not missing:
        return '依赖都已下载（运行时、9008、构建工具）', 'green'
    return f'缺 {len(missing)} 项依赖（{"、".join(missing)}）：先选 e 环境检查', 'yellow'


def env_check():
    """Download what kit/deps.json lists for this platform, then check the build tools in the build environment."""
    import envcheck
    print('环境检查：下载并核对本平台的依赖（都按 kit/deps.json 的地址、大小、sha256）\n')
    bad = envcheck.ensure(P.rt, env_items(), lambda m: print(m, flush=True))
    if bad:
        print(f'\n✗ 有 {len(bad)} 项没下载好：检查网络后再选 e（已下载的部分会接着下）')
        return False
    print('\n依赖都在。检查构建环境里的工具：')
    cmd, env = P.build_command([], WORK, script=os.path.join(KIT, 'kit', 'buildcheck.py'))
    rc = stream(cmd, env)
    print('\n✅ 环境检查通过' if rc == 0 else '\n✗ 构建环境有问题（见上面）')
    return rc == 0


def stream(cmd, env, lines=None):
    """Run a build-side command, echo (and log) its output as it comes (and collect it in `lines`). Returns the exit code."""
    group = {'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True}
    try:
        p = subprocess.Popen(cmd, env=env, cwd=KIT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             encoding='utf-8', errors='replace', bufsize=1, **group)
    except OSError as e:
        print(f'✗ 启动失败：{e}')
        return 127
    try:
        for line in p.stdout:
            print(line, end='', flush=True)
            if lines is not None:
                lines.append(line)
        return p.wait()
    except BaseException:
        stop_tree(p)                    # Ctrl-C / error: no build may keep writing work/ behind the menu
        raise


def stop_tree(p):
    """Terminate a build step and everything it started, and wait for it."""
    if p.poll() is not None:
        return
    print('\n正在停止构建进程 …', flush=True)
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/T', '/F', '/PID', str(p.pid)], capture_output=True, **P.no_window_flags())
        else:
            import signal
            os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=30)
    except (OSError, subprocess.SubprocessError):
        p.kill()
        p.wait()


def xiaomi_choice():
    from tb import doctor
    name, size, md5_prefix, url = doctor.XIAOMI[0]            # newest verified, the one doctor recommends
    return name, size, md5_prefix, url


def md5_mark(path):
    return path + '.md5-ok'


def xiaomi_zip():
    """The Xiaomi package in work/, only once xiaomi_download() has checked its md5 (marker with size and mtime)."""
    name, size, md5_prefix, _ = xiaomi_choice()
    path = os.path.join(WORK, name)
    if not (os.path.isfile(path) and os.path.getsize(path) == size):
        return None
    try:
        with open(md5_mark(path), encoding='utf-8') as f:
            m = json.load(f)
    except (OSError, ValueError):
        return None
    st = os.stat(path)
    ok = m.get('md5', '').startswith(md5_prefix) and m.get('bytes') == st.st_size and m.get('mtime') == int(st.st_mtime)
    return path if ok else None


def xiaomi_download():
    """The newest verified Xiaomi yupei full OTA into work/, checked by size and the md5 in its file name."""
    import envcheck, hashlib, shutil
    name, size, md5_prefix, url = xiaomi_choice()
    dest = os.path.join(WORK, name)
    os.makedirs(WORK, exist_ok=True)
    print(f'小米官方全量包：{name}（{size / 2**30:.1f} GiB）\n来源：{url}\n')
    if not (os.path.isfile(dest) and os.path.getsize(dest) == size):
        free = shutil.disk_usage(WORK).free
        have = os.path.getsize(dest) if os.path.isfile(dest) else 0
        if free < size - have + (2 << 30):
            print(f'✗ 磁盘只剩 {free / 2**30:.1f} GiB，下载要 {(size - have) / 2**30:.1f} GiB')
            return False
        a = envcheck.aria2(P.rt)
        if not a:
            print('✗ 还没有 aria2c：先选 e 环境检查')
            return False
        cmd = [a, *envcheck.aria2_flags(a), '-c', '-x', '16', '-s', '16', '-k', '4M', '--max-tries=20', '--retry-wait=10',
               '--file-allocation=none', '--auto-file-renaming=false', '--allow-overwrite=true',
               '--summary-interval=10', '--console-log-level=warn', '-d', WORK, '-o', name, url]
        if subprocess.run(cmd).returncode != 0 or os.path.getsize(dest) != size:
            print('\n✗ 没下载完：再选一次会接着下')
            return False
    print('核对 md5（文件名里的前 10 位）…', flush=True)
    h = hashlib.md5()
    with open(dest, 'rb') as f:
        for b in iter(lambda: f.read(1 << 24), b''):
            h.update(b)
    if not h.hexdigest().startswith(md5_prefix):
        os.remove(dest)                             # never left where a later build could pick it up
        print(f'✗ md5 {h.hexdigest()} 和文件名里的 {md5_prefix} 不一致：已删除，再选 x 重新下载')
        return False
    st = os.stat(dest)
    with open(md5_mark(dest), 'w', encoding='utf-8') as f:
        json.dump({'md5': h.hexdigest(), 'bytes': st.st_size, 'mtime': int(st.st_mtime)}, f)
    print(f'✅ {name} 大小、md5 都对')
    return True


BUILD_SPACE = 80 << 30
BUILD_CMDS = ('pull', 'import', 'vendor', 'framework', 'bootchain', 'package')


def build_steps():
    name, *_ = xiaomi_choice()
    ver = name.split('-')[2]
    fw = f'work/build/framework/{ver}'
    return [('取联想组件（pull，从这台平板的完整备份）', ['pull']),
            ('导入小米官方包（import）', ['import', os.path.join(WORK, name)]),
            ('vendor 侧（vendor）', ['vendor']),
            ('框架侧，带查找设备（framework）', ['framework']),
            ('框架侧，不带查找设备（framework --no-finddevice）', ['framework', '--no-finddevice']),
            ('启动链，带查找设备（bootchain）', ['bootchain', '--framework-dir', os.path.join(KIT, fw)]),
            ('启动链，不带查找设备（bootchain）', ['bootchain', '--framework-dir', os.path.join(KIT, fw + '-nofind')]),
            ('打包（package）', ['package'])]


def lenovo_parts():
    """Lenovo stock components already pulled into work/lenovo (kept for later upgrades), or []."""
    tools_dir = os.path.join(TOOL, 'tools')
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    from tb import lenovo
    ready = []
    for p in sorted(glob.glob(os.path.join(WORK, 'lenovo', '*', 'lenovo.json'))):
        if not os.path.isfile(os.path.join(os.path.dirname(p), 'vendor.img')):
            continue
        try:
            with open(p, encoding='utf-8') as f:
                info = json.load(f)
        except (OSError, ValueError):
            continue
        if not lenovo.verdict(info):
            ready.append(p)
    return ready


def build(first=0):
    """The whole build: pull -> import -> vendor -> framework x2 -> bootchain x2 -> package.

    pull only when work/lenovo has nothing yet: it can take the stock components from the tablet's backup only while
    the tablet still runs Lenovo's system; later builds (upgrades) reuse what the first one took."""
    import shutil
    if not os.path.isfile(os.path.join(WORK, 'device', 'latest.json')):
        print('✗ 还没有设备档案：先选 1 检查平板（启动链要按这台平板的回滚索引和公钥签）')
        return False
    if not any(_backup_complete(p) for p in glob.glob(os.path.join(WORK, 'backup', '*', 'backup.json'))):
        print('✗ 还没有做完的完整备份：先选 b（中断过的会接着做；构建要用平板自己的联想组件和启动链组件）')
        return False
    if not xiaomi_zip():
        print('✗ 还没有核对过的小米官方包：先选 x 下载（已下载的会核对 md5）')
        return False
    free = shutil.disk_usage(WORK).free
    if free < BUILD_SPACE:
        print(f'✗ 磁盘只剩 {free / 2**30:.0f} GiB：构建大约要 {BUILD_SPACE >> 30} GiB')
        return False
    steps = build_steps()
    if first == 0 and lenovo_parts():
        print(f'已有联想原厂组件（{os.path.relpath(lenovo_parts()[-1], KIT)}），跳过取件（pull）')
        first = 1
    for i, (text, argv) in enumerate(steps[first:], first + 1):
        print(f'\n{"=" * 72}\n[{i}/{len(steps)}] {text}\n{"=" * 72}', flush=True)
        log(f'build step {i}: {argv}')
        t0 = time.monotonic()
        cmd, env = P.build_command(argv, WORK)
        out = []
        rc = stream(cmd, env, out)
        if argv == ['pull'] and rc != 0 and any('不是联想原厂' in l for l in out):
            print('\n✗ 平板上的系统已经不是联想原厂，备份里取不到原厂组件。用联想官方 9008 包取件：'
                  '把联想国行官方包放进 work/，在菜单 a 里输入  pull --package work/<包名>  （会问解压密码），再选 m')
            shutil.rmtree(os.path.join(WORK, 'lenovo'), ignore_errors=True)
            save_progress(0)
            return False
        if rc != 0:
            print(f'\n✗ 第 {i} 步失败（退出码 {rc}）。处理后选 m 会从第 {i} 步接着做；日志在 work/device/')
            save_progress(i - 1)
            return False
        print(f'（第 {i} 步完成，{(time.monotonic() - t0) / 60:.1f} 分钟）')
        save_progress(i)
    save_progress(0)
    print(f'\n✅ 刷机包构建完成：{package_dir()}')
    return True


def progress_path():
    return os.path.join(WORK, 'device', 'kit-build-progress.json')


def save_progress(done):
    with open(progress_path(), 'w', encoding='utf-8') as f:
        json.dump({'done': done, 'xiaomi': xiaomi_choice()[0]}, f)


def load_progress():
    try:
        with open(progress_path(), encoding='utf-8') as f:
            p = json.load(f)
        return p['done'] if p.get('xiaomi') == xiaomi_choice()[0] else 0
    except (OSError, ValueError, KeyError):
        return 0


MENU = [
    (None, '── 准备（不连平板）──', None, False, False),
    ('e', '环境检查：下载、核对全部依赖（第一次用先做这个）', ['env'], False, False),
    ('x', '下载小米官方包（仓库验证过的最新版，约 10 GB，可断点续传）', ['xiaomi'], False, False),
    (None, '── 平板（只读）──', None, False, False),
    ('1', '检查平板（设备档案、ABL、分区表）', ['check'], False, True),
    ('b', '完整备份（约 15 分钟、25 GB；构建和写入都要用）', ['backup'], False, True),
    ('u', '试一下 USB 连接（进 9008 只读一次分区表，然后让平板重启）', ['usb'], False, True),
    (None, '── 构建（不连平板；macOS 约 5 分钟，Windows 约 30 分钟）──', None, False, False),
    ('m', '构建刷机包：取联想组件 → 导入小米包 → vendor → framework → 启动链 → 打包', ['build'], False, False),
    (None, '── 装着 Freedom（只换安卓系统，kShimC 和 Freedom 不动）──', None, False, False),
    ('2', '换安卓系统（带 / 不带查找设备按上次记录）', ['flash', '--stage', 'system'], True, True),
    ('3', '换安卓系统，不带查找设备（清过数据、要重走开机向导时）', ['flash', '--stage', 'system', '--variant', 'nofind'], True, True),
    ('4', '换安卓系统，带查找设备（开机向导完成之后）', ['flash', '--stage', 'system', '--variant', 'find'], True, True),
    (None, '── 没装 Freedom ──', None, False, False),
    ('5', '不清数据升级（upgrade）', ['flash', '--stage', 'upgrade'], True, True),
    ('6', '全新刷入，清数据（first）', ['flash', '--stage', 'first'], True, True),
    ('7', '开机向导之后换带查找设备的 super（after-setup）', ['flash', '--stage', 'after-setup'], True, True),
    (None, '── 恢复 ──', None, False, False),
    ('8', '用完整备份写回当前槽启动链和 super（restore）', ['restore'], True, True),
    ('9', '恢复联想原厂 ZUXOS 1.5.04.495（要联想官方包；清数据、删除 Freedom）', ['restore-stock'], True, True),
    ('10', '原厂 495：B 槽也写成原厂（先做完 9 并开过机）', ['restore-stock', '--slot-b'], True, True),
    (None, '── 其它 ──', None, False, False),
    ('v', '离线核对（刷机包、备份的 sha256，不连平板）', ['verify'], False, False),
    ('r', '生成刷机报告信息（report，不连平板）', ['report'], False, False),
    ('a', '高级：直接输入 tb710fu.py 的参数', [], False, False),
    ('q', '退出', None, False, False),
]


def run_action(item):
    key, text, argv, write, needs_9008 = item
    pkg = package_dir()
    if key == 'a':
        SCREEN.leave()
        line = input('tb710fu.py 参数（例如 flash --stage system --dry-run）：').strip()
        try:
            argv = _split_win_args(line) if P.name == 'Windows' else shlex.split(line)
        except ValueError as e:
            SCREEN.message(text, f'输入格式不对：{e}')
            return
        if not argv:
            return
        needs_9008 = argv[0] in ('check', 'backup', 'flash', 'restore', 'restore-stock') or argv[:2] == ['doctor', '--usb']
    argv = list(argv or [])
    if argv and argv[0] == 'pull' and _pull_needs_backup(argv):
        SCREEN.message(text, '没有做完的完整备份（或指定了 --new-backup）：先选 b 做完整备份（中断过的会接着做），再执行 pull。')
        return
    if needs_9008 and not (os.path.isfile(P.adb()) and os.path.isfile(P.libusb())):
        SCREEN.message(text, '还没有下载 9008 和 adb 用的依赖：先选 e 环境检查。')
        return
    if argv and argv[0] == 'flash':
        given = [a.split('=', 1)[1] for a in argv if a.startswith('--package=')] or \
            [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == '--package']
        if given:
            pkg = os.path.abspath(given[-1])        # the one this command names, also for ensure_nofind()
        elif not pkg:
            SCREEN.message(text, '还没有刷机包：先选 m 构建。')
            return
        else:
            argv += ['--package', pkg]
    if write:
        r = SCREEN.message(text, [
            (text, None, True), ('', None, False),
            ('d  演练：连上平板做完全部检查、打印写入计划，不写（推荐先做）', None, False),
            ('w  正式写入：工具会列出计划，要你输入确认词才写', None, False)],
            footer='d 演练   w 正式写入   Esc 返回', keys=('d', 'w', Key.ESC))
        if r == 'd':
            argv.append('--dry-run')
        elif r != 'w':
            return
    if argv == ['build']:
        done = load_progress()
        if done:
            r = SCREEN.message(text, [(f'上次构建做完了前 {done} 步。', None, True), ('', None, False),
                                      ('c  从第 {} 步接着做'.format(done + 1), None, False),
                                      ('r  从头重新构建', None, False)],
                               footer='c 接着做   r 从头   Esc 返回', keys=('c', 'r', Key.ESC))
            if r == Key.ESC:
                return
            done = done if r == 'c' else 0
    if argv and argv[0] == 'flash':
        SCREEN.leave()
        if not ensure_nofind(pkg):
            input('\n按回车返回菜单…')
            return
    if needs_9008 and not ensure_9008():
        return
    SCREEN.leave()
    print('=' * 72)
    print(text)
    if needs_9008:
        print(BLACK)
    print('=' * 72)
    log(f'run: {argv or key}')
    if argv == ['env']:
        env_check()
    elif argv == ['xiaomi']:
        xiaomi_download()
    elif argv == ['build']:
        build(done)
    elif argv == ['verify']:
        if pkg:
            verify(pkg)
        else:
            print('还没有刷机包')
    elif argv == ['usb']:
        usb_test()
    elif argv and argv[0] in BUILD_CMDS:
        run_build_cmd(argv)
    else:
        tool(argv)
    input('\n按回车返回菜单…')


def main():
    global LOG
    P.enable_terminal()
    setup()
    os.makedirs(os.path.join(WORK, 'device'), exist_ok=True)
    LOG = open(os.path.join(WORK, 'device', f'kit-{datetime.datetime.now():%Y%m%d-%H%M%S}.log'), 'a', encoding='utf-8')
    sys.stdout, sys.stderr = Tee(sys.stdout, LOG), Tee(sys.stderr, LOG)
    log(f'kit start on {P.name}')
    items = [(k, t, True) for k, t, *_ in MENU]
    sel = 1
    try:
        while True:
            def hdr():
                return header(DEV.probe())

            choice = SCREEN.menu(f'{MODEL} 刷机工具 {version()} · {P.name}', hdr, items,
                                 '↑↓ 选择  回车 确认  按编号直达  q 退出', start=sel)
            if choice in (None, 'q'):
                return 0
            sel = [i[0] for i in items].index(choice)
            item = next(i for i in MENU if i[0] == choice)
            try:
                run_action(item)
            except KeyboardInterrupt:
                SCREEN.leave()
                print('\n已取消')
                input('按回车返回菜单…')
    finally:
        SCREEN.leave()
        DEV.stop_adb()
        log('kit exit')
