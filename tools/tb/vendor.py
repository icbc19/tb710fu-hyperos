"""vendor: the vendor side of the new super, from Lenovo's stock images (see docs/porting.md).

  vendor       Lenovo stock + an erofs entry next to every ext4 logical partition in
               /etc/fstab.qcom (the Xiaomi system, system_ext and product are EROFS); avb= flags are kept.
               Matching Lenovo configurations also get the pen action (#87) and the yupei refresh switch (#97).
  odm, vendor_dlkm, system_dlkm   Lenovo stock, unchanged

Output: work/build/vendor/<Lenovo source>/<name>.img, plain filesystems with the AVB footer and hashtree removed
(the build signs them again with the device's rollback indexes), plus vendor.json (sources, changes, sha256).

The vendor is edited in place with e2fsprogs (no root): the ext4 image is grown, its deduplicated blocks are
unshared (`e2fsck -E unshare_blocks`, Android builds use the shared_blocks feature, which e2fsprogs cannot write),
the file is replaced keeping mode, owner and SELinux label, and the image is shrunk back to its minimum.
Every other file keeps its content and metadata.
"""
import glob, hashlib, json, os, re, shutil, struct, subprocess, tempfile, time

from . import avb, layout, lenovo
from .backup import file_sha256
from .sources import WORK, SourceError

LOGICAL = ('system', 'system_ext', 'product', 'vendor', 'vendor_dlkm', 'system_dlkm', 'odm')
FSTAB = '/etc/fstab.qcom'
FPS_SWITCH = b'ro.vendor.fps.switch.default'
DISPLAY_PROP = b'u:object_r:vendor_display_prop:s0'
PROPERTY_CONTEXTS = '/etc/selinux/vendor_property_contexts'
BT_INIT = '/etc/init/android.hardware.bluetooth@1.1-service-qti.rc'
# The four Xiaomi MIPP feature keys (#87): framework turns them off in device_features.xml; a Bluetooth init
# script that already sets any of them is left alone.
PEN_FEATURES = (
    'persist.vendor.bluetooth.mipp.supported',
    'persist.vendor.bluetooth.mipp.pen.supported',
    'persist.vendor.bluetooth.n83.mipp.pen.supported',
    'persist.vendor.bluetooth.p81c.mipp.pen.supported',
)
# The donor stack compares this string property with ro.product.device.
# 0 differs from both yupei and the stack's fallback device name, false.
PEN_INIT = b'''
on boot && property:ro.product.vendor.device=TB710FU && property:ro.product.device=yupei
    setprop persist.vendor.bluetooth.mipp.supported 0
'''
BUILD_PROP = '/build.prop'
PASS = ('odm', 'vendor_dlkm', 'system_dlkm')


# ---------------------------------------------------------------- fstab

def fstab_add_erofs(text):
    """Add an erofs line after every ext4 line of a logical partition (same fs_mgr flags). Idempotent."""
    out, added = [], []
    lines = text.splitlines()
    have = {(l.split()[1], l.split()[2]) for l in lines if l.strip() and not l.lstrip().startswith('#')
            and len(l.split()) >= 5}
    for l in lines:
        out.append(l)
        f = l.split()
        if (len(f) >= 5 and not l.lstrip().startswith('#') and f[2] == 'ext4' and f[0] in LOGICAL
                and 'logical' in f[4].split(',') and (f[1], 'erofs') not in have):
            # same column layout as the ext4 line: replace the type and the mount options
            m = re.match(r'(\s*\S+\s+\S+\s+)ext4(\s+)(\S+)(\s+)(.*)', l)
            out.append(f'{m.group(1)}erofs{m.group(2)[:-1] or " "}{"ro".ljust(len(m.group(3)))}{m.group(4)}{m.group(5)}')
            added.append(f[0])
    return '\n'.join(out) + ('\n' if text.endswith('\n') else ''), added


# ---------------------------------------------------------------- e2fsprogs

def e2tool(name):
    for d in ('', '/opt/homebrew/opt/e2fsprogs/sbin', '/usr/local/opt/e2fsprogs/sbin', '/sbin', '/usr/sbin'):
        p = os.path.join(d, name) if d else shutil.which(name)
        if p and os.access(p, os.X_OK):
            return p
    raise SourceError(f'找不到 {name}：要 e2fsprogs（macOS: brew install e2fsprogs；Linux: apt install e2fsprogs）')


# e2fsprogs writes the current time into the superblock and new inodes; a fixed time keeps builds reproducible
E2FS_ENV = dict(os.environ, LC_ALL='C', E2FSPROGS_FAKE_TIME='1230768000', E2FSCK_TIME='1230768000')


def run(*cmd, ok=(0,)):
    p = subprocess.run(cmd, capture_output=True, text=True, errors='replace', env=E2FS_ENV)
    if p.returncode not in ok:
        raise SourceError(f'{os.path.basename(cmd[0])} 失败（{p.returncode}）：{(p.stdout + p.stderr).strip()[-600:]}')
    return p.stdout + p.stderr


def debugfs(img, *cmds, write=False, missing_ok=None):
    with tempfile.NamedTemporaryFile('w', suffix='.cmd', delete=False) as f:
        f.write('\n'.join(cmds) + '\n')
    try:
        out = run(e2tool('debugfs'), *(['-w'] if write else []), '-f', f.name, img)
    finally:
        os.remove(f.name)
    bad = [l for l in out.splitlines() if re.search(r'(?i)error|not found|could not|invalid|failed', l)]
    if missing_ok and [line.strip() for line in bad] == [f'{missing_ok}: File not found by ext2_lookup']:
        return None
    if bad:
        raise SourceError('debugfs: ' + '; '.join(bad[:5]))
    return out


def fsck_clean(img):
    """e2fsck -fn exits 0 only when the filesystem is clean."""
    return subprocess.run([e2tool('e2fsck'), '-fn', img], capture_output=True, env=E2FS_ENV).returncode == 0


def strip_footer(src, dest):
    """Copy the filesystem part of a partition image (drops hashtree, FEC and AVB footer)."""
    with open(src, 'rb') as f:
        f.seek(-avb.FOOTER_SIZE, 2)
        info = avb.footer_info(f.read(avb.FOOTER_SIZE))
        size = info['original_size'] if info else os.path.getsize(src)
        f.seek(0)
        with open(dest, 'wb') as o:
            left = size
            while left:
                b = f.read(min(left, 1 << 22))
                if not b:
                    raise SourceError(f'{src}: 比 footer 记录的大小短')
                o.write(b)
                left -= len(b)
    return bool(info)


def write_file(img, path, data, mode, uid=0, gid=0, selinux='u:object_r:vendor_file:s0'):
    """Create a file inside an ext4 image with the given mode, owner and security.selinux."""
    with tempfile.TemporaryDirectory() as t:
        new, ea = os.path.join(t, 'new'), os.path.join(t, 'ea')
        with open(new, 'wb') as f:
            f.write(data)
        with open(ea, 'wb') as f:
            f.write(selinux.encode() + b'\0')
        debugfs(img, f'write {new} {path}', f'sif {path} mode 0{0o100000 | mode:o}',
                f'sif {path} uid {uid}', f'sif {path} gid {gid}',
                f'ea_set -f {ea} {path} security.selinux', write=True)
        st = debugfs(img, f'stat {path}')
        got = (int(re.search(r'Mode:\s+0?([0-7]+)', st).group(1), 8),
               int(re.search(r'User:\s+(\d+)', st).group(1)),
               int(re.search(r'Group:\s+(\d+)', st).group(1)))
        ea2 = os.path.join(t, 'ea2')
        debugfs(img, f'ea_get -f {ea2} {path} security.selinux')
        got += (open(ea2, 'rb').read().rstrip(b'\0'),)
    want = (mode, uid, gid, selinux.encode())
    if got != want:
        raise SourceError(f'{path}: 新建文件元数据不对 {got}')


def append_context(img, path, lines):
    """Append lines to a text context file inside the image, keeping mode, owner and label."""
    with tempfile.TemporaryDirectory() as t:
        old = os.path.join(t, 'old')
        debugfs(img, f'dump {path} {old}')
        text = open(old, 'rb').read()
    add = [l for l in lines if l.encode() not in text]
    if not add:
        return []
    if text and not text.endswith(b'\n'):
        text += b'\n'
    replace_file(img, path, text + ''.join(f'{l}\n' for l in add).encode())
    return add


def _xiaomi_displayfeature_dir():
    return os.path.join(WORK, 'build', 'xiaomi-displayfeature')


def overlay_xiaomi_displayfeature(img):
    """Copy the staged Xiaomi displayfeature HAL files into the Lenovo vendor image.

    The staging directory is only present in the local refresh-rate experiment; a
    normal build without it leaves the vendor image unchanged.
    """
    stage = _xiaomi_displayfeature_dir()
    manifest = os.path.join(stage, 'files.sha256')
    if not os.path.exists(manifest):
        return None
    want = {}
    for line in open(manifest):
        h, p = line.split(None, 1)
        want[p.strip()] = h
    files = []
    for rel in sorted(want):
        src = os.path.join(stage, 'files', rel.lstrip('/'))
        data = open(src, 'rb').read()
        got = hashlib.sha256(data).hexdigest()
        if got != want[rel]:
            raise SourceError(f'displayfeature staging 文件变了：{rel}')
        path = '/' + rel.lstrip('/')
        if path.startswith('/bin/hw/'):
            mode, uid, gid, label = 0o755, 0, 2000, 'u:object_r:hal_lenovodisplay_default_exec:s0'
        elif path.startswith('/etc/'):
            mode, uid, gid, label = 0o644, 0, 0, 'u:object_r:vendor_configs_file:s0'
        else:
            mode, uid, gid, label = 0o644, 0, 0, 'u:object_r:vendor_file:s0'
        write_file(img, path, data, mode, uid, gid, label)
        files.append({'path': path, 'bytes': len(data), 'sha256': got})
    fctx, sctx, pctx, props = [], [], [], []
    for name, out in (('vendor_file_contexts.add', fctx), ('vendor_service_contexts.add', sctx),
                      ('vendor_property_contexts.add', pctx), ('display-props.add', props)):
        p = os.path.join(stage, name)
        if os.path.exists(p):
            out.extend(l.strip() for l in open(p) if l.strip() and not l.startswith('#'))
    fadd = append_context(img, '/etc/selinux/vendor_file_contexts', fctx)
    sadd = append_context(img, '/etc/selinux/vendor_service_contexts', sctx)
    padd = append_context(img, '/etc/selinux/vendor_property_contexts', pctx)
    badd = append_context(img, BUILD_PROP, props)
    return {'stage': os.path.realpath(stage), 'files': files, 'file_contexts_added': fadd,
            'service_contexts_added': sadd, 'property_contexts_added': padd, 'props_added': badd}


def replace_file(img, path, data):
    """Replace a file inside an ext4 image, keeping mode, owner and security.selinux."""
    st = debugfs(img, f'stat {path}')
    mode = int(re.search(r'Mode:\s+0?([0-7]+)', st).group(1), 8)
    uid = int(re.search(r'User:\s+(\d+)', st).group(1))
    gid = int(re.search(r'Group:\s+(\d+)', st).group(1))
    with tempfile.TemporaryDirectory() as t:
        ea = os.path.join(t, 'ea')
        debugfs(img, f'ea_get -f {ea} {path} security.selinux')
        selinux = open(ea, 'rb').read()
        new = os.path.join(t, 'new')
        open(new, 'wb').write(data)
        debugfs(img, f'rm {path}', f'write {new} {path}', f'sif {path} mode 0{0o100000 | mode:o}',
                f'sif {path} uid {uid}', f'sif {path} gid {gid}', f'ea_set -f {ea} {path} security.selinux',
                write=True)
    st2 = debugfs(img, f'stat {path}')
    with tempfile.TemporaryDirectory() as t:
        ea2 = os.path.join(t, 'ea')
        debugfs(img, f'ea_get -f {ea2} {path} security.selinux')
        label = open(ea2, 'rb').read()
    got = (int(re.search(r'Mode:\s+0?([0-7]+)', st2).group(1), 8), int(re.search(r'User:\s+(\d+)', st2).group(1)),
           int(re.search(r'Group:\s+(\d+)', st2).group(1)), label)
    if got != (mode, uid, gid, selinux):
        raise SourceError(f'{path}: 替换后元数据不对 {got}')


def apply_pen_init(img):
    info = debugfs(img, f'stat {BT_INIT}', missing_ok=BT_INIT)
    if info is None:
        return f'跳过：没有 {BT_INIT}'
    inode_type = re.search(r'(?m)^Inode:\s+\d+\s+Type:\s+(\S+)', info)
    if not inode_type:
        raise SourceError(f'debugfs 无法读取 {BT_INIT} 的 inode 类型')
    if inode_type.group(1) != 'regular':
        return f'跳过：{BT_INIT} 不是普通文件'
    with tempfile.TemporaryDirectory() as tmp:
        rc = os.path.join(tmp, 'bluetooth.rc')
        debugfs(img, f'dump {BT_INIT} {rc}')
        with open(rc, 'rb') as source:
            original = source.read()
    services = [line.split(b'#', 1)[0].split() for line in original.splitlines()]
    target = [fields for fields in services if fields[:2] == [b'service', b'vendor.bluetooth-1-1-qti']]
    if len(target) != 1:
        return f'跳过：蓝牙服务段匹配到 {len(target)} 项'
    if len(target[0]) < 3 or not target[0][2].startswith(b'/'):
        return '跳过：蓝牙服务缺少预期的可执行文件路径'
    if any(name.encode() in original for name in PEN_FEATURES):
        return '跳过：蓝牙 rc 已含 MIPP 配置，保留原文件'
    replace_file(img, BT_INIT, original.rstrip(b'\n') + b'\n' + PEN_INIT)
    return f'已应用：{BT_INIT}'


def apply_refresh_switch(img):
    """Restore yupei's switch and label it with Lenovo's readable display property type (#97)."""
    files = {}
    with tempfile.TemporaryDirectory() as tmp:
        for path in ('/build.prop', PROPERTY_CONTEXTS):
            info = debugfs(img, f'stat {path}', missing_ok=path)
            if info is None:
                return f'跳过：没有 {path}'
            inode = re.search(r'(?m)^Inode:\s+\d+\s+Type:\s+(\S+)', info)
            if not inode:
                raise SourceError(f'debugfs 无法读取 {path} 的 inode 类型')
            if inode.group(1) != 'regular':
                return f'跳过：{path} 不是普通文件'
            local = os.path.join(tmp, os.path.basename(path))
            debugfs(img, f'dump {path} {local}')
            with open(local, 'rb') as source:
                files[path] = source.read()

    props = [line.partition(b'=') for line in files['/build.prop'].splitlines()]
    device = [v.strip() for k, _, v in props if k.strip() == b'ro.product.vendor.device']
    if device != [b'TB710FU']:
        return '跳过：vendor 机型不匹配或不唯一'
    values = [v.strip() for k, _, v in props if k.strip() == FPS_SWITCH]
    if values and values != [b'true']:
        return '跳过：刷新率开关已有其他值或重复定义'

    rules = [line.split() for line in files[PROPERTY_CONTEXTS].splitlines() if line.strip()]
    anchors = [r[1:] for r in rules if r[0] == b'ro.vendor.display.']
    if len(anchors) != 1 or anchors[0] not in ([DISPLAY_PROP], [DISPLAY_PROP, b'prefix'],
                                               [DISPLAY_PROP, b'prefix', b'string']):
        return '跳过：未找到唯一的联想显示属性前缀映射'
    exact_rule = [FPS_SWITCH, DISPLAY_PROP, b'exact', b'bool']
    existing = [r for r in rules if r[0] == FPS_SWITCH]
    if existing and existing != [exact_rule]:
        return '跳过：刷新率开关已有其他属性映射或重复定义'
    for rule in rules:
        name = rule[0]
        if (name not in (b'ro.vendor.', FPS_SWITCH) and name.startswith(b'ro.vendor.') and
                FPS_SWITCH.startswith(name) and rule[2:3] != [b'exact']):
            return '跳过：已有更具体的 vendor 属性前缀覆盖刷新率开关'

    # Validate both halves before changing either file. A failed write aborts the temporary image build.
    additions = []
    if not values:
        additions.append(('/build.prop', FPS_SWITCH + b'=true'))
    if not existing:
        additions.append((PROPERTY_CONTEXTS, b' '.join(exact_rule)))
    for path, line in additions:
        original = files[path]
        newline = b'' if original.endswith(b'\n') else b'\n'
        replace_file(img, path, original + newline + line + b'\n')
    if not additions:
        return '已存在：属性值和标签均匹配'
    return '已应用：' + '、'.join(path for path, _ in additions)


def _crc32c_table():
    t = []
    for i in range(256):
        c = i
        for _ in range(8):
            c = (c >> 1) ^ 0x82F63B78 if c & 1 else c >> 1
        t.append(c)
    return t


_CRC32C = _crc32c_table()


def crc32c(data, crc=0xFFFFFFFF):
    """Raw CRC32C (Castagnoli) without the final inversion, as ext4's metadata checksums use it."""
    for b in data:
        crc = _CRC32C[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc


def normalize_ext4(img):
    """Make an edited ext4 image the same on every platform (#106). In the primary and every backup copy:
      - s_kbytes_written ("Lifetime writes") = 0: e2fsprogs adds its own I/O count on close, which differs between
        macOS and Cygwin;
      - the group descriptor table is zeroed after the last group: resize2fs -M leaves the descriptors of the groups
        it removed there, and their contents depend on block placement while the image was larger.
    Nothing reads either. Returns the number of superblock / descriptor copies changed."""
    with open(img, 'r+b') as f:
        f.seek(1024)
        sb = f.read(1024)
        if struct.unpack_from('<H', sb, 0x38)[0] != 0xEF53:
            raise SourceError(f'{img} 不是 ext4')
        first, log_bs = struct.unpack_from('<II', sb, 0x14)
        bpg = struct.unpack_from('<I', sb, 0x20)[0]
        bs = 1024 << log_bs
        compat, incompat, ro_compat = struct.unpack_from('<III', sb, 0x5C)
        is64 = bool(incompat & 0x80)
        blocks = struct.unpack_from('<I', sb, 0x04)[0] | (struct.unpack_from('<I', sb, 0x150)[0] << 32 if is64 else 0)
        desc = struct.unpack_from('<H', sb, 0xFE)[0] if is64 else 32
        groups = (blocks - first + bpg - 1) // bpg
        if compat & 0x200:                                  # sparse_super2: the two backups named in the superblock
            backups = [g for g in struct.unpack_from('<II', sb, 0x24C) if g]
        elif ro_compat & 0x1:                               # sparse_super: groups 1 and powers of 3, 5, 7
            backups = sorted({1} | {p ** k for p in (3, 5, 7) for k in range(1, 40) if p ** k < groups})
        else:
            backups = list(range(1, groups))
        used = groups * desc                                # bytes of live descriptors
        gdt_end = -(-used // bs) * bs                       # to the end of the last descriptor block
        changed = 0
        for g in [0] + [g for g in backups if g < groups]:
            base = (first + g * bpg) * bs
            off = 1024 if g == 0 else base
            f.seek(off)
            b = bytearray(f.read(1024))
            if struct.unpack_from('<H', b, 0x38)[0] != 0xEF53 or (g and struct.unpack_from('<H', b, 0x5A)[0] != g):
                raise SourceError(f'{img}：第 {g} 组的超级块位置不对')
            if struct.unpack_from('<Q', b, 0x178)[0]:
                struct.pack_into('<Q', b, 0x178, 0)
                if ro_compat & 0x400:                       # metadata_csum: superblock checksum over the first 0x3FC
                    struct.pack_into('<I', b, 0x3FC, crc32c(bytes(b[:0x3FC])))
                f.seek(off)
                f.write(b)
                changed += 1
            if incompat & 0x10:                             # meta_bg: descriptors are spread out, leave them
                continue
            gdt = (base // bs + 1) * bs if bs > 1024 or g else 2048   # descriptors start in the block after the superblock
            f.seek(gdt + used)
            tail = f.read(gdt_end - used)
            if tail.strip(b'\0'):
                f.seek(gdt + used)
                f.write(bytes(len(tail)))
                changed += 1
    return changed


def edit_vendor(src, dest):
    """Add EROFS fstab entries and apply matching pen and refresh configurations."""
    strip_footer(src, dest)
    e2fsck, resize = e2tool('e2fsck'), e2tool('resize2fs')
    with open(dest, 'r+b') as f:                    # room to unshare the deduplicated blocks
        f.truncate(os.path.getsize(dest) + (1 << 30))
    run(resize, dest)
    run(e2fsck, '-fy', '-E', 'unshare_blocks', dest, ok=(0, 1))
    if 'shared_blocks' in run(e2tool('dumpe2fs'), '-h', dest):
        raise SourceError('vendor: unshare_blocks 没成功')
    with tempfile.TemporaryDirectory() as t:
        old = os.path.join(t, 'fstab')
        debugfs(dest, f'dump {FSTAB} {old}')
        text = open(old).read()
    new, added = fstab_add_erofs(text)
    if added:
        replace_file(dest, FSTAB, new.encode())
    pen_status = apply_pen_init(dest)
    refresh_status = apply_refresh_switch(dest)
    df = overlay_xiaomi_displayfeature(dest)
    if not fsck_clean(dest):
        raise SourceError('vendor: 改完后 e2fsck 检查不干净')
    run(resize, '-M', dest)
    normalize_ext4(dest)                            # last write: the image is the same on every platform (#106)
    if not fsck_clean(dest):
        raise SourceError('vendor: 收缩后 e2fsck 检查不干净')
    return {'file': FSTAB, 'erofs_added': added, 'pen_hid': pen_status, 'refresh_switch': refresh_status,
            'before_sha256': hashlib.sha256(text.encode()).hexdigest(),
            'after_sha256': hashlib.sha256(new.encode()).hexdigest(), 'displayfeature': df}


def latest_lenovo():
    c = sorted(glob.glob(os.path.join(WORK, 'lenovo', '*', 'lenovo.json')), key=os.path.getmtime)
    return os.path.dirname(c[-1]) if c else None


def build(lenovo_dir=None):
    lenovo_dir = lenovo_dir or latest_lenovo()
    if not lenovo_dir or not os.path.exists(os.path.join(lenovo_dir, 'lenovo.json')):
        raise SourceError('没有联想原厂组件：先跑 tb710fu.py pull')
    with open(os.path.join(lenovo_dir, 'lenovo.json')) as f:
        info = json.load(f)
    errs = lenovo.verdict(info)
    if errs:
        raise SourceError(f'{lenovo_dir} 不能用来构建：' + '；'.join(errs))
    root = os.path.join(WORK, 'build', 'vendor')
    src = os.path.realpath(lenovo_dir)
    # output name from the source folder name: keep letters (any script), digits, . _ -, replace the rest
    name = re.sub(r'[^\w.-]', '_', os.path.basename(src)).lstrip('.') or 'lenovo'
    out = os.path.join(root, name)
    o = os.path.realpath(out)
    if src == o or src.startswith(o + os.sep):
        raise SourceError(f'来源 {lenovo_dir} 就在输出目录 {out} 里，替换输出会删掉来源：把来源放到别处')
    try:
        with open(os.path.join(out, 'vendor.json')) as f:
            prev = os.path.realpath(json.load(f).get('lenovo', ''))
    except (OSError, ValueError):
        prev = None
    if prev and prev != src:
        raise SourceError(f'{out} 是另一个来源（{prev}）的构建结果，不覆盖：改一下来源目录名，或先删掉它')
    print(f'vendor 侧：{lenovo_dir} → {out}')
    os.makedirs(root, exist_ok=True)
    # build in a temporary folder and swap it in at the end: a failed rebuild never damages the previous result
    tmp = tempfile.mkdtemp(prefix=f'.{name}-new-', dir=root)
    old = None
    try:
        res = _build(lenovo_dir, info, tmp)
        if os.path.exists(out):
            old = tempfile.mkdtemp(prefix=f'.{name}-old-', dir=root)
            os.rmdir(old)
            os.rename(out, old)
        os.rename(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        if old and not os.path.exists(out):
            os.rename(old, out)
        raise
    if old:
        shutil.rmtree(old, ignore_errors=True)
    return out, res


def _build(lenovo_dir, info, out):
    res = {'lenovo': os.path.realpath(lenovo_dir), 'lenovo_files': info.get('files', {}), 'images': {}}
    for n in PASS:
        src = os.path.join(lenovo_dir, f'{n}.img')
        if not os.path.exists(src):
            raise SourceError(f'联想原厂组件里没有 {n}.img')
        print(f'  {n}：原样（去掉 AVB footer）', flush=True)
        strip_footer(src, os.path.join(out, f'{n}.img'))
    print('  vendor：fstab 加 erofs …', flush=True)
    change = edit_vendor(os.path.join(lenovo_dir, 'vendor.img'), os.path.join(out, 'vendor.img'))
    res['changes'] = {'vendor': [change]}
    for n in ('vendor',) + PASS:
        p = os.path.join(out, f'{n}.img')
        with open(p, 'rb') as f:
            fs, _ = layout.fs_type(f.read(4096))
        res['images'][n] = {'bytes': os.path.getsize(p), 'sha256': file_sha256(p), 'fs': fs}
    res['created'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    with open(os.path.join(out, 'vendor.json'), 'w') as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    return res


def report(out, res):
    print('\n==== vendor 侧 ====')
    for n, i in res['images'].items():
        print(f'{n:12} {i["fs"]:5} {i["bytes"] / 2**20:8.1f} MiB  sha256 {i["sha256"][:16]}…')
    for c in res['changes']['vendor']:
        print(f'vendor {c["file"]}：加了 erofs 条目 {", ".join(c["erofs_added"]) or "（已有，没改）"}')
        if 'pen_hid' in c:
            print(f'vendor 手写笔 HID：{c["pen_hid"]}')
        if 'refresh_switch' in c:
            print(f'vendor 刷新率开关：{c["refresh_switch"]}')
        df = c.get('displayfeature')
        if df:
            print(f'vendor displayfeature：{len(df["files"])} 个文件（{sum(f["bytes"] for f in df["files"]) / 2**20:.1f} MiB），'
                  f'文件上下文 +{len(df["file_contexts_added"])}，服务上下文 +{len(df["service_contexts_added"])}，'
                  f'属性上下文 +{len(df["property_contexts_added"])}，显示属性 +{len(df["props_added"])}')
        else:
            print('vendor displayfeature：跳过（没有 staging）')
    print(f'\n✅ {out}')
    return True
