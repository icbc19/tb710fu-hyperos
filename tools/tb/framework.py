"""framework: system, system_ext and product of the new super, from the official Xiaomi Pad 8 (yupei) images.

Every change and its reason is listed in docs/porting.md ("框架侧"). In short:
  system      media.settings.xml commented out (the Lenovo vendor has no media_profiles_vendor.xml: zygote aborts);
              product/pangu/system and mi_ext's system permission file moved in (Xiaomi's vendor overlays them at
              boot, the Lenovo vendor does not); Lenovo Tab Pen Plus and magnetic cover (hall_irq) key layouts
              (double tap to wake goes through the vendor touchstub, #119)
  system_ext  miui-services.jar patched: Xiaomi eye-care settings also drive the AOSP night display
  product     mi_ext/product merged in (same reason as pangu); build.prop: 4 KiB pages, no lcd_density,
              Xiaomi Pad 8 identity taken from the yupei odm (the Lenovo odm would otherwise make the device
              "TB710FU" to the Xiaomi framework), stylus on, skiagl;
              the two USB NCM overlays from work/overlay/ when present; Xiaomi Camera patched for the Lenovo camera
              HAL (front camera role, persist check; tb/miuicamera.py, #48), its stale prebuilt oat/ dropped; the system
              updater (app/Updater) removed: it would fetch Xiaomi Pad 8's own OTA, whose firmware is for another SoC (#49)
Files keep the uid/gid/mode/SELinux label of the official images; added files take them from a named source.

Output: work/build/framework/<version>[-nofind][-debug]/{system,system_ext,product}.img + framework.json.
Needs erofs-utils (fsck.erofs, mkfs.erofs), and for the camera fix Java, apktool, zipalign and apksigner.
"""
import errno, glob, json, os, re, shutil, stat, subprocess, sys, tarfile, time, uuid

from pathlib import Path
from xml.dom import minidom

from . import layout, miuicamera, miuiservices
from .vendor import DISPLAYFEATURE_VERSION, PEN_FEATURES
from .backup import file_sha256
from .sources import WORK, SourceError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from erofs_meta import Erofs  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KEYLAYOUTS = ('Vendor_17ef_Product_617f.kl',   # Lenovo Tab Pen Plus
              'hall_irq.kl')                   # magnetic cover: hall sensor keys -> sleep / wake (#54)
OVERLAYS = ('TB710FUTetheringOverlay.apk', 'TB710FUConnectivityOverlay.apk')
MTIME = 1230768000

# Xiaomi Pad 8 identity as the yupei odm reports it (odm/etc/build.prop of OS4.0.5.0.XPZCNXM)
YUPEI_ID = {'brand': 'Xiaomi', 'device': 'yupei', 'manufacturer': 'Xiaomi', 'model': '25097RP43C',
            'name': 'yupei', 'marketname': 'Xiaomi Pad 8', 'cert': '25097RP43C'}

DEBUG_RC = """# TB710FU debug build: keep adb in the USB configuration
on property:sys.boot_completed=1 && property:sys.usb.config=mtp
    setprop sys.usb.config mtp,adb

on property:sys.boot_completed=1 && property:sys.usb.config=none
    setprop sys.usb.config adb
"""


def tool(name):
    p = shutil.which(name)
    if not p:
        raise SourceError(f'找不到 {name}：要 erofs-utils（macOS: brew install erofs-utils；Linux: apt install erofs-utils）')
    return p


def finder_file(name):
    """macOS Finder / Spotlight metadata (.DS_Store, AppleDouble ._*) that can appear in an extracted tree on a Mac."""
    return name == '.DS_Store' or name.startswith('._')


def rmtree(path):
    """shutil.rmtree that survives Finder dropping a .DS_Store into a directory while it is being removed."""
    for attempt in range(5):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError as e:
            if e.errno != errno.ENOTEMPTY or attempt == 4:
                raise
            time.sleep(0.2)


def extract(img, dest):
    if os.path.exists(dest):
        rmtree(dest)
    os.makedirs(dest)
    p = subprocess.run([tool('fsck.erofs'), f'--extract={dest}', img], capture_output=True, text=True)
    if p.returncode:
        raise SourceError(f'fsck.erofs 解包 {img} 失败：{(p.stdout + p.stderr)[-400:]}')


def meta_of(img, cache):
    if os.path.exists(cache) and os.path.getmtime(cache) > os.path.getmtime(img):
        return json.load(open(cache))
    m = Erofs(img).walk()
    json.dump(m, open(cache, 'w'))
    return m


def move(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if os.path.lexists(dst) and not os.path.isdir(dst):
        os.remove(dst)
    shutil.move(src, dst)


class Stage:
    """An extracted partition plus the metadata of every path that did not come from its own image."""

    def __init__(self, name, root, meta, version=''):
        self.name, self.root, self.meta, self.extra, self.defaulted = name, root, meta, {}, []
        self.skipped = []                              # macOS metadata files left out of the image
        # fixed filesystem UUID: mkfs.erofs picks a random one, which makes every build of the same tree differ
        self.uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f'tb710fu:{version}:{name}'))

    def add(self, rel, meta, mode=None):
        m = dict(meta)
        if mode is not None:
            m['mode'] = mode
        self.extra[rel] = m

    def lookup(self, rel, is_dir):
        m = self.extra.get(rel) or self.meta.get(rel)
        if m:
            return m
        parent = self.extra.get(os.path.dirname(rel) or '.') or self.meta.get(os.path.dirname(rel) or '.') or {}
        self.defaulted.append(rel)
        return {'uid': parent.get('uid', 0), 'gid': parent.get('gid', 0),
                'mode': 0o040755 if is_dir else 0o100644,
                'xattrs': {k: v for k, v in parent.get('xattrs', {}).items() if k == 'security.selinux'}}

    def mkfs(self, img):
        """Write the staged tree as a PAX tar (with xattrs), drop the tree, then mkfs.erofs --tar=f.

        (mkfs.erofs 1.9 reads large members of a tar more than once, so the tar cannot come from a pipe.)
        """
        tpath = img + '.tar'
        t = tarfile.open(tpath, 'w', format=tarfile.PAX_FORMAT, encoding='utf-8', errors='surrogateescape')
        entries = ['.']
        for r, dirs, files in os.walk(self.root):
            dirs.sort()
            for x in dirs + sorted(files):
                rel = os.path.relpath(os.path.join(r, x), self.root)
                if finder_file(x) and rel not in self.meta and rel not in self.extra:
                    self.skipped.append(rel)           # never part of an Android image; would get defaulted metadata
                    if x in dirs:
                        dirs.remove(x)
                    continue
                entries.append(rel)
        for rel in entries:
            full = os.path.join(self.root, rel)
            st = os.lstat(full)
            m = self.lookup(rel, stat.S_ISDIR(st.st_mode))
            ti = tarfile.TarInfo('.' if rel == '.' else './' + rel)
            ti.uid, ti.gid, ti.mode, ti.mtime = m['uid'], m['gid'], m['mode'] & 0o7777, MTIME
            ti.pax_headers = {f'SCHILY.xattr.{k}': bytes.fromhex(v).decode('utf-8', 'surrogateescape')
                              for k, v in m.get('xattrs', {}).items()}
            if stat.S_ISLNK(st.st_mode):
                ti.type, ti.linkname = tarfile.SYMTYPE, os.readlink(full)
                t.addfile(ti)
            elif stat.S_ISDIR(st.st_mode):
                ti.type = tarfile.DIRTYPE
                t.addfile(ti)
            else:
                ti.size = st.st_size
                with open(full, 'rb') as fh:
                    t.addfile(ti, fh)
        t.close()
        rmtree(self.root)                              # the tar has everything now; keeps the peak disk use down
        if os.path.exists(img):
            os.remove(img)
        p = subprocess.run([tool('mkfs.erofs'), '-b4096', '-zlz4hc,9', f'-T{MTIME}', f'-U{self.uuid}', '--tar=f', img, tpath],
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.remove(tpath)
        if p.returncode:
            raise SourceError(f'mkfs.erofs {self.name} 失败：{p.stderr.decode(errors="replace")[-400:]}')
        return len(entries)


# ---------------------------------------------------------------- edits

def edit_lines(path, fn):
    lines = open(path, encoding='utf-8', errors='surrogateescape').read().splitlines()
    out = fn(lines)
    open(path, 'w', encoding='utf-8', errors='surrogateescape').write('\n'.join(out) + '\n')


def use_lenovo_pen_hid(system, product):
    """Apply both framework-side overrides, or return the reason for skipping them."""
    path = Path(product.root).resolve() / 'etc/cust_features/device_features.xml'
    if path.resolve() != path:
        return 'product 配置路径含符号链接'
    try:
        features = path.read_bytes()
    except FileNotFoundError:
        return '没有 product/etc/cust_features/device_features.xml'

    # Match real XML elements (comments and whitespace can vary between releases).
    with minidom.parseString(features) as doc:
        if doc.documentElement.tagName != 'cust_features':
            return 'product 配置的 XML 根元素不匹配'
        entries = doc.getElementsByTagName('bool')
        for name in PEN_FEATURES:
            matches = [e for e in entries if e.getAttribute('name') == name]
            if len(matches) != 1:
                return f'{name} 匹配到 {len(matches)} 项'
            entry = matches[0]
            if entry.parentNode.nodeName != 'cust_feature' or entry.parentNode.parentNode is not doc.documentElement:
                return f'{name} 的 XML 层级不匹配'
            node = entry.firstChild
            if (node is None or node.nextSibling is not None or node.nodeType != node.TEXT_NODE
                    or node.data.strip() not in ('true', 'false')):
                return f'{name} 不是预期的布尔值'
            node.data = node.data.replace('true', 'false')
        product_xml = doc.toxml(encoding='UTF-8')

    # The native SKU reader opens this literal path. Preserve any donor-owned
    # native config until its layout has been checked; never follow image symlinks.
    root = Path(system.root).resolve()
    native = root / 'mi_ext/product/etc/cust_features/device_features.xml'
    if native.resolve() != native or not (root / 'mi_ext').is_dir():
        return '原生 SKU 配置目录布局不匹配'
    dirs = [root / 'mi_ext/product', native.parent.parent, native.parent]
    for directory in dirs:
        if directory.exists() and not directory.is_dir():
            return '原生 SKU 配置路径含非目录条目'
    if native.exists():
        return '底包已有原生 SKU 配置，保留原文件'

    for directory in dirs:
        if not directory.exists():
            directory.mkdir()
            system.add(directory.relative_to(root).as_posix(), system.meta['mi_ext'])
    overrides = ''.join(f'        <bool name="{name}">false</bool>\n' for name in PEN_FEATURES)
    native.write_text(f'<cust_features>\n    <cust_feature>\n{overrides}    </cust_feature>\n</cust_features>\n',
                      encoding='utf-8')
    system.add(native.relative_to(root).as_posix(), system.meta['system/etc/init/apexd.rc'], 0o100644)
    path.write_bytes(product_xml)
    return None


FACE_ARRAYS = ('support_face_unlock_region_global', 'support_face_unlock_region_dom')
FACE_BOOLS = ('support_multi_face_input', 'support_multi_face_input_global', 'support_tee_face_unlock')


def disable_face_unlock(path):
    """Xiaomi Settings shows face unlock when the current region is in support_face_unlock_region_* (MiuiFaceManager.
    isHardwareDetected -> isFaceFeatureSupport). The Lenovo vendor has no Xiaomi face service, so the entry crashes
    (#118). Empty both region lists and turn the face flags off; returns what changed, or the reason for skipping."""
    s = open(path, encoding='utf-8', errors='surrogateescape').read()
    done = []
    for name in FACE_ARRAYS:
        pat = re.compile(r'(<string-array name="%s">)(.*?)(</string-array>)' % re.escape(name), re.S)
        found = pat.findall(s)
        if len(found) != 1:
            return f'跳过：{name} 不是唯一一处'
        if found[0][1].strip():
            s = pat.sub(lambda m: m.group(1) + '\n    ' + m.group(3), s)
            done.append(name)
    for name in FACE_BOOLS:
        pat = re.compile(r'<bool name="%s">(true|false)</bool>' % re.escape(name))
        found = pat.findall(s)
        if len(found) > 1:
            return f'跳过：{name} 有多处'
        if found == ['true']:
            s = pat.sub(f'<bool name="{name}">false</bool>', s)
            done.append(name)
    open(path, 'w', encoding='utf-8', errors='surrogateescape').write(s)
    return '已关闭：' + '、'.join(done) if done else '已经是关闭的'


def patch_device_features(path):
    """The yupei fpsList has 120/90/60 while the panel, the UI and the display HAL also do 144.
    Add 144 so the MIUI refresh-rate policy accepts the selection instead of falling back to 60 (#97)."""
    s = open(path, encoding='utf-8', errors='surrogateescape').read()
    m = re.search(r'<integer-array name="fpsList">.*?</integer-array>', s, re.S)
    if not m:
        raise SourceError('device_features/yupei.xml 里找不到 fpsList')
    nums = [int(x) for x in re.findall(r'<item>(\d+)</item>', m.group(0))]
    if 144 in nums:
        return False
    body = ''.join(f'        <item>{n}</item>\n' for n in sorted(set(nums) | {144}, reverse=True))
    block = '<integer-array name="fpsList">\n' + body + '    </integer-array>'
    open(path, 'w', encoding='utf-8', errors='surrogateescape').write(s[:m.start()] + block + s[m.end():])
    return True


def system_prop(lines, debug):
    out = []
    for l in lines:
        if l.startswith('media.settings.xml=/vendor/etc/media_profiles_vendor.xml'):
            l = '# TB710FU: the Lenovo vendor has no media_profiles_vendor.xml\n#' + l
        if debug and l in ('ro.adb.secure=1', 'ro.debuggable=0'):
            l = l[:-1] + ('0' if 'secure' in l else '1')
        out.append(l)
    if debug:
        out += ['', '# TB710FU debug build', 'persist.sys.usb.config=adb', 'persist.service.adb.enable=1']
    return out


def product_prop(lines, miext, keep_finddevice, debug):
    drop = {'ro.product.build.no_bionic_page_size_macro', 'ro.sf.lcd_density'}

    def edit(l):
        """The TB710FU form of one build.prop line, or None to leave it out. Applied to product's own lines and to
        the merged mi_ext lines alike: a later line with the same key wins, so a key fixed only in product would
        be overridden by mi_ext (#116)."""
        k = l.split('=', 1)[0] if '=' in l and not l.startswith('#') else None
        if k in drop:
            return '# removed for TB710FU (4 KiB-page kernel, native density): ' + l
        if k == 'ro.product.cpu.pagesize.max':
            return 'ro.product.cpu.pagesize.max=4096'
        if k and k.startswith('ro.product.product.'):
            return None                                    # replaced by the identity below
        return l

    out = [e for e in map(edit, lines) if e is not None]
    out += ['', '# ---- merged from mi_ext/etc/build.prop (mi_ext is merged into product) ----']
    for l in miext:
        if l and not l.startswith('#') and not l.startswith('ro.vendor.build.ab_ota_partitions='):
            e = edit(l)
            if e is not None:
                out.append(e)
    out += ['', '# ---- TB710FU ----',
            '# Xiaomi Pad 8 identity (from the yupei odm); product first, so the Lenovo odm does not win',
            'ro.product.property_source_order=product,odm,vendor,system_ext,system']
    out += [f'ro.product.product.{k}={v}' for k, v in YUPEI_ID.items()]
    out += ['persist.sys.stylus.enable=1',
            '# wireless display colours: Skia/Vulkan TextureView YUV->RGB is wrong here, GL is right',
            'debug.hwui.renderer=skiagl']
    if debug:
        out += ['', '# TB710FU debug build', 'ro.adb.secure=0', 'ro.debuggable=1']
    # the value that takes effect is the last one
    last = {}
    for l in out:
        if '=' in l and not l.startswith('#'):
            k, v = l.split('=', 1)
            last[k] = v
    for k in drop:
        if k in last:
            raise SourceError(f'product build.prop：{k} 仍然生效')
    if last.get('ro.product.cpu.pagesize.max', '4096') != '4096':
        raise SourceError('product build.prop：ro.product.cpu.pagesize.max 不是 4096')
    return out


def build(xiaomi_dir=None, keep_finddevice=True, debug=False):
    if not xiaomi_dir:
        # finished imports only: glob skips the hidden temporary folders of an import in progress
        c = sorted(glob.glob(os.path.join(WORK, 'xiaomi', '*', 'xiaomi.json')), key=os.path.getmtime)
        xiaomi_dir = os.path.dirname(c[-1]) if c else None
    if not xiaomi_dir or not os.path.exists(os.path.join(xiaomi_dir, 'xiaomi.json')):
        raise SourceError('没有小米官方组件：先跑 tb710fu.py import')
    info = json.load(open(os.path.join(xiaomi_dir, 'xiaomi.json')))
    tag = info['version'] + ('' if keep_finddevice else '-nofind') + ('-debug' if debug else '')
    out = os.path.join(WORK, 'build', 'framework', tag)
    stage = os.path.join(out, 'stage')
    os.makedirs(stage, exist_ok=True)
    img = {n: os.path.join(xiaomi_dir, f'{n}.img') for n in ('system', 'system_ext', 'product', 'mi_ext')}
    print(f'框架侧：{xiaomi_dir} → {out}')
    print('  读元数据、解包 system / system_ext / product / mi_ext …', flush=True)
    meta = {n: meta_of(img[n], os.path.join(out, f'meta_{n}.json'))
            for n in ('system', 'system_ext', 'product', 'mi_ext')}
    for n in ('system', 'system_ext', 'product', 'mi_ext'):
        extract(img[n], os.path.join(stage, n))
    S = Stage('system', os.path.join(stage, 'system'), meta['system'], info['version'])
    E = Stage('system_ext', os.path.join(stage, 'system_ext'), meta['system_ext'], info['version'])
    P = Stage('product', os.path.join(stage, 'product'), meta['product'], info['version'])
    M = os.path.join(stage, 'mi_ext')
    changes = {'system': [], 'system_ext': [], 'product': []}
    sysroot = os.path.join(S.root, 'system')

    # system_ext: the Xiaomi displayfeature eye care needs kernel/panel nodes the Lenovo vendor does not have.
    # Mirror the blue-light filter into the AOSP night display so the Settings entries still do something (#122).
    print('  system_ext：护眼模式同步到 AOSP 夜间显示（apktool 解包 miui-services.jar 的 dex → 补丁 → 重新打包）…', flush=True)
    fw = os.path.join(E.root, 'framework')
    jar = os.path.join(fw, 'miui-services.jar')
    if not os.path.isfile(jar):
        raise SourceError('system_ext 里没有 framework/miui-services.jar：这个小米版本没核对过')
    ms = miuiservices.build(jar, jar + '.tb710fu', os.path.join(out, 'miuiservices'))
    if ms['patched']:
        os.replace(jar + '.tb710fu', jar)         # same path: keeps the official uid/gid/mode/SELinux label
        # compiled against the old dex (ART would refuse them and fall back to JIT), and the fs-verity metadata
        # generated for the old files; files without .fsv_meta are ordinary (no product file has one)
        stale = [jar + '.fsv_meta', jar + '.prof', jar + '.prof.fsv_meta']
        for arch in glob.glob(os.path.join(fw, 'oat', '*')):
            stale += [os.path.join(arch, f'miui-services.{x}{m}') for x in ('odex', 'vdex', 'art') for m in ('', '.fsv_meta')]
        gone = sorted(os.path.relpath(f, E.root) for f in stale if os.path.isfile(f))
        for f in stale:
            if os.path.isfile(f):
                os.remove(f)
        ms['removed'] = gone
        changes['system_ext'].append('framework/miui-services.jar：护眼模式同步到 AOSP 夜间显示（' + ms['dex']
                                     + '），去掉旧的 ' + '、'.join(gone))
    else:
        print(f'  ⚠ 护眼补丁跳过（{ms["reason"]}）：miui-services.jar 原样保留，护眼模式不起作用，见 #122', flush=True)
        changes['system_ext'].append(f'护眼模式补丁跳过：{ms["reason"]}')

    # system
    edit_lines(os.path.join(sysroot, 'build.prop'), lambda ls: system_prop(ls, debug))
    changes['system'].append('build.prop: media.settings.xml 注释掉' + ('；调试版 adb' if debug else ''))
    for name in KEYLAYOUTS:
        kl = 'system/usr/keylayout/' + name
        shutil.copyfile(os.path.join(REPO, 'hyperos', 'keylayout', name), os.path.join(S.root, kl))
        S.add(kl, meta['system']['system/usr/keylayout/Generic.kl'], 0o100644)
        changes['system'].append(kl)
    if debug:
        rc2 = 'system/etc/init/tb710fu_adb.rc'
        open(os.path.join(S.root, rc2), 'w').write(DEBUG_RC)
        S.add(rc2, meta['system']['system/etc/init/apexd.rc'], 0o100644)
    px = 'system/etc/permissions/privapp-permissions-system-miext.xml'
    move(os.path.join(M, px), os.path.join(S.root, px))
    S.add(px, meta['mi_ext'][px])
    changes['system'].append(px + '（来自 mi_ext）')
    pg = os.path.join(P.root, 'pangu', 'system')
    moved = 0
    for r, dirs, files in os.walk(pg, topdown=True):
        for x in sorted(dirs) + sorted(files):
            src = os.path.join(r, x)
            rel = os.path.relpath(src, pg)
            if finder_file(x) and 'pangu/system/' + rel not in meta['product']:
                continue
            if '/com.tms.' in '/' + rel or rel.startswith('framework/oat') and 'com.tms.' in rel:
                continue                       # Xiaomi NFC payment jars (no NFC here)
            dst_rel = 'system/' + rel
            if os.path.isdir(src) and not os.path.islink(src):
                os.makedirs(os.path.join(S.root, dst_rel), exist_ok=True)
                if dst_rel not in meta['system']:
                    S.add(dst_rel, meta['product']['pangu/system/' + rel])
            else:
                shutil.copy2(src, os.path.join(S.root, dst_rel), follow_symlinks=False)
                S.add(dst_rel, meta['product']['pangu/system/' + rel])
                moved += 1
    rmtree(os.path.join(P.root, 'pangu'))
    changes['system'].append(f'product/pangu/system → system（{moved} 个文件，不含 com.tms.* NFC jar）')

    # product
    mp = os.path.join(M, 'product')
    merged = 0
    for r, dirs, files in os.walk(mp):
        for x in sorted(dirs) + sorted(files):
            src = os.path.join(r, x)
            rel = os.path.relpath(src, mp)
            if finder_file(x) and 'product/' + rel not in meta['mi_ext']:
                continue
            dst = os.path.join(P.root, rel)
            if os.path.isdir(src) and not os.path.islink(src):
                os.makedirs(dst, exist_ok=True)
                if rel not in meta['product']:
                    P.add(rel, meta['mi_ext']['product/' + rel])
            else:
                if os.path.lexists(dst):
                    os.remove(dst)
                shutil.copy2(src, dst, follow_symlinks=False)
                P.add(rel, meta['mi_ext']['product/' + rel])
                merged += 1
    changes['product'].append(f'mi_ext/product 合并进来（{merged} 个文件）')
    skipped = use_lenovo_pen_hid(S, P)
    if skipped:
        changes['product'].append(f'手写笔 HID：跳过框架侧 MIPP 配置（{skipped}）')
    else:
        changes['product'].append('关闭四项小米蓝牙 MIPP 功能声明')
        changes['system'].append('在原生 SKU 解析器读取的位置安装四项手写笔配置')
    miext_prop = open(os.path.join(M, 'etc', 'build.prop'), encoding='utf-8', errors='surrogateescape').read()
    edit_lines(os.path.join(P.root, 'etc', 'build.prop'),
               lambda ls: product_prop(ls, miext_prop.splitlines(), keep_finddevice, debug))
    changes['product'].append('build.prop：4K 页、去掉 lcd_density、小米平板 8 身份、手写笔、skiagl')
    df = os.path.join(P.root, 'etc', 'device_features', 'yupei.xml')
    if not os.path.isfile(df):
        raise SourceError('product 里没有 etc/device_features/yupei.xml：这个小米版本没核对过')
    changes['product'].append('device_features/yupei.xml：人脸解锁（' + disable_face_unlock(df) + '，#118）')
    # 144 Hz only with the displayfeature HAL that vendor installs for this same verified Xiaomi version: without it
    # the entry is offered but does nothing (package checks vendor really has the HAL from this package, #97)
    if info['version'] == DISPLAYFEATURE_VERSION:
        fps144 = patch_device_features(df) or 'already'
        changes['product'].append('device_features/yupei.xml：fpsList 加入 144（#97）'
                                  + ('' if fps144 is True else '（已有 144，未改）'))
    else:
        fps144 = False
        changes['product'].append(f'device_features/yupei.xml：fpsList 不加 144（displayfeature HAL 只验证过 '
                                  f'{DISPLAYFEATURE_VERSION}，#97）')
    for ov in OVERLAYS:
        src = os.path.join(WORK, 'overlay', ov)
        if os.path.exists(src):
            shutil.copyfile(src, os.path.join(P.root, 'overlay', ov))
            P.add('overlay/' + ov, meta['product']['overlay/NcmTetheringResCommon_Sys.apk'], 0o100644)
            changes['product'].append('overlay/' + ov)
        else:
            print(f'  ⚠ 没有 work/overlay/{ov}：USB 网络共享（NCM）在 Mac 上可能用不了（见 hyperos/README.md）')
    cam_dir = os.path.join(P.root, 'priv-app', 'MiuiCamera')
    cam = os.path.join(cam_dir, 'MiuiCamera.apk')
    if not os.path.isfile(cam):
        raise SourceError('product 里没有 priv-app/MiuiCamera/MiuiCamera.apk：这个小米版本没核对过')
    print('  小米相机前摄修复（apktool 解包 → 补角色表、去 persist 自检 → 重新打包签名）…', flush=True)
    patched = cam + '.tb710fu'
    where = miuicamera.build(cam, patched, os.path.join(out, 'miuicamera'))
    os.replace(patched, cam)                      # same path: keeps the official uid/gid/mode/SELinux label
    shutil.rmtree(os.path.join(cam_dir, 'oat'), ignore_errors=True)
    left = sorted(set(os.listdir(cam_dir)) - {'MiuiCamera.apk'})
    if left:
        raise SourceError(f'priv-app/MiuiCamera 里多出 {left}：打补丁不该留下别的文件')
    changes['product'].append(f'priv-app/MiuiCamera：前摄角色表（{where["role_table"]}）、persist 自检'
                              f'（{where["lut_check"]}），测试密钥重签，去掉旧的 oat/')
    still_status = '已应用' if where['lenovo_stills'] else '跳过（主 dex 未验证，见 #88）'
    changes['product'].append(f'priv-app/MiuiCamera：全尺寸拍照和单摄人像修复{still_status}')
    # The system updater downloads and installs Xiaomi Pad 8 (yupei) OTAs: SM8750 firmware and vendor, never meant
    # for this tablet. Upgrades go through this project (flash --stage upgrade) instead (#49).
    upd = os.path.join(P.root, 'app', 'Updater')
    if not os.path.isfile(os.path.join(upd, 'Updater.apk')):
        raise SourceError('product 里没有 app/Updater/Updater.apk：这个小米版本没核对过，系统更新的位置变了')
    rmtree(upd)
    changes['product'].append('去掉 app/Updater（系统自带更新：会下载小米平板 8 的整包，#49）')
    if not keep_finddevice:
        shutil.rmtree(os.path.join(P.root, 'priv-app', 'MIUIFindDeviceCN'), ignore_errors=True)
        changes['product'].append('去掉 priv-app/MIUIFindDeviceCN（开机向导用）')
    if debug:
        ak = os.path.join(P.root, 'etc', 'security', 'adb_keys')
        pub = os.path.expanduser('~/.android/adbkey.pub')
        if os.path.exists(pub):
            os.makedirs(os.path.dirname(ak), exist_ok=True)
            open(ak, 'a').write(open(pub).read())
            P.add('etc/security/adb_keys', meta['product']['etc/build.prop'], 0o100644)
            changes['product'].append('etc/security/adb_keys（本机 adb 公钥）')

    # images
    res = {'xiaomi': xiaomi_dir, 'version': info['version'], 'find_device': keep_finddevice, 'debug': debug,
           'changes': changes, 'fps144': bool(fps144), 'miuicamera': where, 'miuiservices': ms, 'images': {}}
    for st in (S, P) + ((E,) if ms['patched'] else ()):
        print(f'  打包 {st.name}（EROFS lz4hc）…', flush=True)
        t0 = time.time()
        n = st.mkfs(os.path.join(out, f'{st.name}.img'))
        print(f'    {n} 个条目，{time.time() - t0:.0f} 秒；没有元数据、按父目录默认的 {len(st.defaulted)} 个', flush=True)
        res.setdefault('defaulted', {})[st.name] = st.defaulted[:50]
        if st.skipped:
            print(f'    没打包 {len(st.skipped)} 个 macOS 访达元数据文件（{", ".join(st.skipped[:3])}…）', flush=True)
    rmtree(M)
    if not ms['patched']:
        shutil.copyfile(img['system_ext'], os.path.join(out, 'system_ext.img'))
    for n in ('system', 'system_ext', 'product'):
        p = os.path.join(out, f'{n}.img')
        with open(p, 'rb') as f:
            fs, _ = layout.fs_type(f.read(4096))
        res['images'][n] = {'bytes': os.path.getsize(p), 'sha256': file_sha256(p), 'fs': fs}
    res['created'] = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    with open(os.path.join(out, 'framework.json'), 'w') as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    return out, res


def report(out, res):
    print('\n==== 框架侧 ====')
    for n, i in res['images'].items():
        print(f'{n:11} {i["fs"]:5} {i["bytes"] / 2**30:6.2f} GiB  sha256 {i["sha256"][:16]}…')
    for part, cs in res['changes'].items():
        for c in cs:
            print(f'{part:8} {c}')
    for part, d in res.get('defaulted', {}).items():
        if d:
            print(f'⚠ {part}：{len(d)} 个条目没有元数据，按父目录默认，例如 {d[:3]}')
    print(f'\n✅ {out}')
    return True
