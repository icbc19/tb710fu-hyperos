"""vendor: the vendor side of the new super, from Lenovo's stock images (see docs/porting.md).

  vendor       Lenovo stock + an erofs entry next to every ext4 logical partition in
               /etc/fstab.qcom (the Xiaomi system, system_ext and product are EROFS); avb= flags are kept.
               Matching Lenovo configurations also get the pen action (#87), the yupei refresh switch (#97)
               an empty IMTService for Find Device (#89, tools/mtdstub/) and an ITouchFeature that passes
               Xiaomi's double tap to wake switch to the Lenovo touch driver (#119, tools/touchstub/);
               the backlight-to-nits map from the Lenovo product as a static overlay, which the Xiaomi automatic
               brightness ramp needs (#134, tb/brightness.py; Java, apktool, zipalign, apksigner).
  odm, vendor_dlkm, system_dlkm   Lenovo stock, unchanged

Output: work/build/vendor/<Lenovo source>/<name>.img, plain filesystems with the AVB footer and hashtree removed
(the build signs them again with the device's rollback indexes), plus vendor.json (sources, changes, sha256).

The vendor is edited in place with e2fsprogs (no root): the ext4 image is grown, its deduplicated blocks are
unshared (`e2fsck -E unshare_blocks`, Android builds use the shared_blocks feature, which e2fsprogs cannot write),
the file is replaced keeping mode, owner and SELinux label, and the image is shrunk back to its minimum.
Every other file keeps its content and metadata.
"""
import glob, hashlib, json, os, re, shutil, struct, subprocess, tempfile, time

from . import avb, brightness, layout, lenovo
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
PASS = ('odm', 'vendor_dlkm', 'system_dlkm')

TOOLS = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEPOLICY = '/etc/selinux/vendor_sepolicy.cil'
PLAT_PUB = '/etc/selinux/plat_pub_versioned.cil'
SEPOLICY_VERS = '/etc/selinux/plat_sepolicy_vers.txt'
FILE_CONTEXTS = '/etc/selinux/vendor_file_contexts'
SERVICE_CONTEXTS = '/etc/selinux/vendor_service_contexts'


def stub_cil(domain, title, clients, extra=''):
    """A vendor HAL domain like Lenovo's own (hal_lenovodisplay_default), reduced to what a small AIDL service
    needs: started by init, registers with servicemanager, called by `clients`. {v} is the vendor policy
    version (34.0 -> 34_0)."""
    lines = [f'; {title}']
    for t in (domain, domain + '_exec', domain + '_service'):
        lines += [f'(type {t})', f'(roletype object_r {t})']
    lines += [f'(typeattributeset domain ({domain}))', f'(typeattributeset halserverdomain ({domain}))',
              f'(typeattributeset file_type ({domain}_exec))', f'(typeattributeset exec_type ({domain}_exec))',
              f'(typeattributeset vendor_file_type ({domain}_exec))',
              f'(typeattributeset service_manager_type ({domain}_service))',
              f'(typeattributeset hal_service_type ({domain}_service))',
              f'(typeattributeset protected_service ({domain}_service))',
              f'(allow init_{{v}} {domain}_exec (file (read getattr map execute open)))',
              f'(allow init_{{v}} {domain} (process (transition)))',
              f'(allow {domain} {domain}_exec (file (read getattr map execute open entrypoint)))',
              f'(dontaudit init_{{v}} {domain} (process (noatsecure)))',
              f'(allow init_{{v}} {domain} (process (siginh rlimitinh)))',
              f'(typetransition init_{{v}} {domain}_exec process {domain})',
              f'(allow {domain} servicemanager_{{v}} (binder (call transfer)))',
              f'(allow servicemanager_{{v}} {domain} (binder (transfer)))',
              f'(allow {domain} servicemanager_{{v}} (fd (use)))',
              f'(allow servicemanager_{{v}} {domain} (dir (search)))',
              f'(allow servicemanager_{{v}} {domain} (file (read open)))',
              f'(allow servicemanager_{{v}} {domain} (process (getattr)))',
              f'(allow {domain} {domain}_service (service_manager (add find)))']
    lines += [f'(allow {c}_{{v}} {domain}_service (service_manager (find)))' for c in clients]
    lines += [f'(allow {c}_{{v}} {domain} (binder (call transfer)))' for c in clients]
    lines += [f'(allow {domain} {c}_{{v}} (binder (transfer)))' for c in clients]
    return '\n'.join(lines) + '\n' + extra


def stub_vintf(package, interface):
    return ('<manifest version="1.0" type="device">\n'
            '    <hal format="aidl">\n'
            f'        <name>{package}</name>\n'
            '        <version>1</version>\n'
            '        <interface>\n'
            f'            <name>{interface}</name>\n'
            '            <instance>default</instance>\n'
            '        </interface>\n'
            '    </hal>\n'
            '</manifest>\n').encode()


# Small vendor AIDL services built from tools/<name>/ (checked-in binary + sha256, never built here).
# Each entry: name, instance, files, contexts, the platform types its rules use, the SELinux text and the
# vendor properties it needs (key, value, property type, kind for vendor_property_contexts).
#
# mtdstub (#89): an empty IMTService, so Find Device stops waiting forever for Xiaomi's TEE service.
MTD = {
    'name': 'mtdstub',
    'instance': 'vendor.xiaomi.hardware.aidl.mtdservice.IMTService/default',
    'bin': '/bin/hw/vendor.xiaomi.hardware.aidl.mtdservice-stub',
    'rc': '/etc/init/vendor.xiaomi.hardware.aidl.mtdservice-stub.rc',
    'rc_text': (b'# Empty IMTService for Find Device (TB710FU, tb710fu-hyperos #89)\n'
                b'service vendor.mtdservice-stub /vendor/bin/hw/vendor.xiaomi.hardware.aidl.mtdservice-stub\n'
                b'    class hal\n'
                b'    user nobody\n'
                b'    group nobody\n'),
    'vintf': '/etc/vintf/manifest/vendor.xiaomi.hardware.aidl.mtdservice-stub.xml',
    'vintf_text': stub_vintf('vendor.xiaomi.hardware.aidl.mtdservice', 'IMTService'),
    'file_context': (r'/(vendor|system/vendor)/bin/hw/vendor\.xiaomi\.hardware\.aidl\.mtdservice-stub'
                     '    u:object_r:tb_mtdstub_exec:s0'),
    'domain': 'tb_mtdstub',
    'platform': ('init', 'servicemanager', 'platform_app', 'system_app', 'system_server'),
    'cil': stub_cil('tb_mtdstub', 'Empty IMTService for Find Device (TB710FU, tb710fu-hyperos #89)',
                    ('platform_app', 'system_app', 'system_server')),
    'props': (),
}
# touchstub (#119): ITouchFeature for Xiaomi's "double tap to wake" switch, written to the Lenovo touch
# driver's /proc/gesture_control. The node is root-owned (init may not chown /proc files), so the service runs
# as root in its own domain, allowed to write proc files only. ro.vendor.touchfeature.type bit 0 tells the
# framework (TouchWakeUpFeatureManager) the HAL supports double tap; it is labelled with the QTI public vendor
# property type, which system_server and the Settings app can read.
TOUCH = {
    'name': 'touchstub',
    'instance': 'vendor.xiaomi.hw.touchfeature.ITouchFeature/default',
    'bin': '/bin/hw/vendor.xiaomi.hw.touchfeature-stub',
    'rc': '/etc/init/vendor.xiaomi.hw.touchfeature-stub.rc',
    'rc_text': (b'# ITouchFeature double tap to wake -> /proc/gesture_control (TB710FU, tb710fu-hyperos #119)\n'
                b'service vendor.touchfeature-stub /vendor/bin/hw/vendor.xiaomi.hw.touchfeature-stub\n'
                b'    class hal\n'
                b'    user root\n'
                b'    group system\n'),
    'vintf': '/etc/vintf/manifest/vendor.xiaomi.hw.touchfeature-stub.xml',
    'vintf_text': stub_vintf('vendor.xiaomi.hw.touchfeature', 'ITouchFeature'),
    'file_context': (r'/(vendor|system/vendor)/bin/hw/vendor\.xiaomi\.hw\.touchfeature-stub'
                     '    u:object_r:tb_touchstub_exec:s0'),
    'domain': 'tb_touchstub',
    'platform': ('init', 'servicemanager', 'platform_app', 'system_app', 'system_server', 'proc'),
    'cil': stub_cil('tb_touchstub', 'ITouchFeature double tap to wake (TB710FU, tb710fu-hyperos #119)',
                    ('platform_app', 'system_app', 'system_server'),
                    '(allow tb_touchstub proc_{v} (file (read write open getattr)))\n'),
    'props': ((b'ro.vendor.touchfeature.type', b'1', b'vendor_public_vendor_default_prop', b'int'),),
}
STUBS = (MTD, TOUCH)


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


def _stat(img, path):
    """Return debugfs stat output, or None when the path does not exist."""
    try:
        return debugfs(img, f'stat {path}')
    except SourceError as e:
        if 'File not found by ext2_lookup' in str(e):
            return None
        raise


# Xiaomi displayfeature AIDL HAL from the yupei OS4.0.12.0 OTA (#97). Each entry is
# (source partition, source path, source sha256, installed path, installed sha256).
# The installed hashes differ because DT_NEEDED/DT_SONAME "libc++.so" is rewritten to
# "libcxx.so" (same length). yupei's libc++ is installed as /lib64/libcxx.so so the new
# service loads the libc++ version it was built against (the Lenovo vendor has neither).
DISPLAYFEATURE_FILES = (
    ('vendor', '/bin/hw/vendor.xiaomi.hardware.displayfeature_aidl-service', '536179621c28c6f0aef12c744f722465ee038b15b95126768b78341ba348ef34', '/bin/hw/vendor.xiaomi.hardware.displayfeature_aidl-service', '8ad9a791c4fc36431848125c0f3d2213b1e0de9b00541093def97ace2d7061d9'),
    ('vendor', '/etc/vintf/manifest/vendor.xiaomi.hardware.displayfeature_aidl-service.xml', '253a815642469389117fdb980d158e93635c36e21d1cda5c06cc706abe2c0e24', '/etc/vintf/manifest/vendor.xiaomi.hardware.displayfeature_aidl-service.xml', '253a815642469389117fdb980d158e93635c36e21d1cda5c06cc706abe2c0e24'),
    ('odm', '/lib64/hw/displayfeature.default.so', 'b36617381b4327ad4236c227c4858f1a374c6e21cf3920792a915f8e2c6140e7', '/lib64/hw/displayfeature.default.so', 'a5e6513d67fb61ae8f318257699f1947260e7a0d889c6fff432e7a3caabde050'),
    ('odm', '/lib64/libMiDispDevManager.so', '21b9a5a8988ea99a1fae0080b251a6d51f001d93e07c8b2afbed3453a1674ea2', '/lib64/libMiDispDevManager.so', '51de69b6898911c3d680990d82a09a78614f163d3aecc76157500b8ebd8a992f'),
    ('odm', '/lib64/libadaptivehdr.so', '0a050532b500c0111147dd9b2ed67eb9a6c9d8e4937f7cec08667ca818adc45e', '/lib64/libadaptivehdr.so', '1944e9d28d829dfebae4a6870caabc2d35bf09058f43286d37d29e06cc114b63'),
    ('odm', '/lib64/libcolortempmode.so', 'dd71846f997fad978bd09702abe6652f73474085da67e5192ca97b0a1a8efde3', '/lib64/libcolortempmode.so', 'bea4abf350880891c3781412d718942ee16a6d7636145b3d9cb0809094293677'),
    ('odm', '/lib64/libdisplaycount.so', '5ee612efebd2e9f0fd54a94f42bde64e274391e476eb9cf4228ea90ae4f576cc', '/lib64/libdisplaycount.so', '37d24765277a24088085af63cd3b1f1a6ccee7a5e30ae9f52fdb9ba6d8af9e81'),
    ('odm', '/lib64/libdisplaylog.so', '19dd734a38657cf88e4cb7c4a4bf6a2385401a273705b517ce28b882f6780124', '/lib64/libdisplaylog.so', '6eb829b96453979440b3ef82bb9413382b2980323bb3eee30ac7ebca127cd52d'),
    ('odm', '/lib64/libdither.so', '37456ed5303d387a41ef8a26cd258a66b6ffdb7ad1fb253cd7ef0ba3a751425e', '/lib64/libdither.so', 'bbffc97d51759845bbd16cf0153ac1c8001f4c6ffdbfed70557897535e9101d6'),
    ('odm', '/lib64/libdynamicelvss.so', '532d411cdde60ed494bb397c787d0e22ed503feca0388f66b7b7d829cdaa8f81', '/lib64/libdynamicelvss.so', '28b10d6ed5863a2c30b9aba27a17b4a9610afacd0d67fac526f1fd172cc6a569'),
    ('odm', '/lib64/libeyecare.so', '15d069f78efeeadba8ec9418e775d04f6a0f2898b6cb0df9060eccb831c93b93', '/lib64/libeyecare.so', '6a81e289f14d8395cf68792b8ded71ce95105921a0530a814089a69de3ed01fe'),
    ('odm', '/lib64/libflatmode.so', 'c921435bb0431d76a98563c6d72aa68a0029adb0cfb0da9756a5b2b5432c99c3', '/lib64/libflatmode.so', 'f1d027558b3d52a495fd5f2dbb6ca6ce8ce38e1b162d479eefe0fb9781e366d1'),
    ('odm', '/lib64/libfpsmonitor.so', '85587375e823b172e6f03c4faf9e6b6b768897f31c1a353f6d3a0b06e7c5d54b', '/lib64/libfpsmonitor.so', 'de15ea57aace948d81a35b28c3dd8364049b40dcc55c29265150d73ed7a08e5b'),
    ('odm', '/lib64/libhistprocess.so', '940eba6ee935efc21c4ebcb6127aea24d69238b6e9d9e2ef1f2964b603d7f7b5', '/lib64/libhistprocess.so', 'f178d22274f431bb73038bf8df8612f2a5d03abf97883e76aaf6dd7097919564'),
    ('odm', '/lib64/libmi-stc-HW-modulate.so', 'a761169fc864b2419267695abc4662c0e4ed0803a7d38e86f5e0c9fa66f0c353', '/lib64/libmi-stc-HW-modulate.so', '5db70a4bd623ffbc80a6a311433c73a21a36ae70b0586bd7743f4f34539e7c67'),
    ('odm', '/lib64/libmiBrightness.so', '74a10f00580feb1f17cb7c92810880ecd7c006f23d132aa32639dfa52cebdfc0', '/lib64/libmiBrightness.so', '560bde9c1def210f8f81c93a36ed33f5c1b6fde8243beea6dbbdbf83366a399a'),
    ('odm', '/lib64/libmiClstc.so', '5960401b68fc3d093b28bae580dcc97403e87e5d66e2165e7a734f422b34f994', '/lib64/libmiClstc.so', '1b67a4f10df0e6d2a516c26001a5b3684209be363dd9cc7a11eec65f1068a3c7'),
    ('odm', '/lib64/libmiSensorCtrl.so', '2a8312df96620921cddef0660725a65a29e360c10eea8cb268063b1093a0d7e6', '/lib64/libmiSensorCtrl.so', 'b04c132020591d18562c8b2ca8c7bee81bda565d0a0fe6ba4a05ccf4ef79f2a1'),
    ('odm', '/lib64/libmiXmlParser.so', 'c7f2716e5972d409f7bfc6f65283dab3804b2ab3a503c817202ef228168baaef', '/lib64/libmiXmlParser.so', '6af972c2146acb3729d0ee192ca243d9e2d07b43e0bfd365ef67fcdaff5637e2'),
    ('odm', '/lib64/libmi_dspp.so', '583c92067c8f6c45b822b211703dbf397669379633f9d5ff7ea83f36864eb8bb', '/lib64/libmi_dspp.so', '187e950cc594209d6c1eaf2d70f8535cc29bc84fe6335d0a11b6a0d103151d53'),
    ('odm', '/lib64/libmieventnodewatch.so', '2dddb97167f1980e44146cbb55b18fdce8d634247dd379a520f2547a5f38d4f5', '/lib64/libmieventnodewatch.so', 'db4e1efea4aaf7a0109091bdb782c3ca35cf23e74761d50e1a5e7ecd5eda9b3a'),
    ('odm', '/lib64/libpaperMode.so', 'de4d34c704759986ded890c9e3a587c0b5e0202a0bb798b9d401ec471eb61f97', '/lib64/libpaperMode.so', '5d564e621fbfd6a47cc9a94566e79da637144251da46b510bbaf7b1661027591'),
    ('odm', '/lib64/librhytheyecare.so', '61afa2396999579c9dd23dd021e5d43897d98a0fc7fea52d10aa14ad3d567c2b', '/lib64/librhytheyecare.so', '97500533b1cc580bb69d8130f74be7276fff2c2146c71106b6fa0af2f1d05ffe'),
    ('odm', '/lib64/libsdr2hdr.so', '57bc2952dcff27ff1737a755733f0c93bbff5cfce1d2c6768b5acac62af4bc66', '/lib64/libsdr2hdr.so', '435bfef596dd6eab3b598af429dd180c2e6c5dd2dfd74871b0beb7df1fe8f6ee'),
    ('odm', '/lib64/libsre.so', '9259fc16dddd4f5793c4389cafa94481223d0d856b4be2b5e79637a2311802d7', '/lib64/libsre.so', 'e68d5a988200ab0319271a7b41334d021954f2d885ab4e5d9fc46dede4c92832'),
    ('odm', '/lib64/libtruetone.so', 'b3704f60f1c504358b0481421259e04e738bea3e95c3650f5a4139ec6423e6fc', '/lib64/libtruetone.so', '2c3ecfbf7688790cedcc95c33542ae7f329d896b51809b88e4ce6679c84219c4'),
    ('odm', '/lib64/libvideomode.so', '96104c096ea807e168f23569c5138012b967f3f8903d22bdf6c09b15997ed438', '/lib64/libvideomode.so', '884c8be8d50e7ae2cd2bf978a0f9362d8456cfc788d5f6aa25b8de2d29698fe5'),
    ('vendor', '/lib64/vendor.xiaomi.hardware.displayfeature_aidl-V2-ndk.so', '0aa49c4cd04346f435b6ad98650b5cf52a41d69e526eea43c11cc24536583429', '/lib64/vendor.xiaomi.hardware.displayfeature_aidl-V2-ndk.so', 'cd901ba5ca38db59f0d269ac7e3490c7fccf28baa9fd18d796b3398c466808bf'),
    ('vendor', '/lib64/libc++.so', '794eb8fafd7be35da3725e9ec0b15189c6f4f2544f5b78afd8a647dde5b69195', '/lib64/libcxx.so', 'b0a6c1b8a547abc88d1ea30fd086468673dff2bd2b2d5e793e86f5243ba17624'),
)
# The donor rc also starts /vendor/bin/displayfeature and chowns Xiaomi-only sysfs nodes.
# Those files/nodes are not part of the Lenovo vendor, so only the AIDL HAL service is installed.
DISPLAYFEATURE_VERSION = 'OS4.0.12.0.XPZCNXM'
DISPLAYFEATURE_RC = (
    b'service vendor.displayfeatureaidl-hal /vendor/bin/hw/vendor.xiaomi.hardware.displayfeature_aidl-service\n'
    b'    class hal\n'
    b'    user system\n'
    b'    group system graphics\n'
)
# Its own domain like yupei's vendor_hal_displayfeature_xiaomi_default (the Lenovo display HAL domain cannot open
# /dev/vndbinder: the service aborted at start, #101).
DISPLAYFEATURE_DOMAIN = 'tb_displayfeature'
DISPLAYFEATURE_FILE_CONTEXTS = (
    '/(vendor|system/vendor)/bin/hw/vendor\\.xiaomi\\.hardware\\.displayfeature_aidl-service u:object_r:tb_displayfeature_exec:s0',
)
DISPLAYFEATURE_SERVICE_CONTEXTS = (
    'vendor.xiaomi.hardware.displayfeature_aidl.IDisplayFeature/default u:object_r:tb_displayfeature_service:s0',
)
DISPLAYFEATURE_PROPERTY_CONTEXTS = (
    'ro.vendor.mi_sf. u:object_r:vendor_display_prop:s0',
)
# ro.vendor.fps.switch.default is already added by #100; do not duplicate it here.
DISPLAYFEATURE_PROPS = (
    'ro.vendor.mi_sf.new_dynamic_refresh_rate=120,60:5',       # MI-SF dynamic refresh ranges
    'ro.vendor.mi_sf.support_aidl_display_config=true',       # MI-SF uses the displayfeature AIDL service
    'ro.vendor.display.dynamic_refresh_rate=120,90,60,50:100,60,5',  # panel refresh modes
    'ro.vendor.display.default_fps=60',
    'ro.vendor.display.type=lcd',
    'ro.vendor.display.mode_change_optimize.enable=true',
    'debug.sf.set_idle_timer_ms=1100',
)

# {v} is the vendor policy version (34.0 -> 34_0), checked against plat_pub_versioned.cil before use.
# What yupei's policy allows its displayfeature domain, kept to the types the Lenovo vendor and the platform have:
# vndbinder (Qualcomm display services), hwbinder (display config HAL in the composer), the display properties and
# data, and the clients that call it (SurfaceFlinger, system_server, Settings).
DISPLAYFEATURE_CLIENTS = ('platform_app', 'priv_app', 'system_app', 'system_server', 'surfaceflinger')
DISPLAYFEATURE_PLATFORM = ('init', 'servicemanager', 'vndservicemanager', 'hwservicemanager', 'vndbinder_device',
                           'hwbinder_device', 'property_socket', 'boot_status_prop', 'mnt_vendor_file',
                           'persist_debug_prop', 'default_prop') + DISPLAYFEATURE_CLIENTS
DISPLAYFEATURE_VENDOR_TYPES = ('vendor_display_prop', 'vendor_display_vendor_data_file', 'vendor_persist_display_file',
                               'vendor_qdisplay_service',
                               'vendor_hal_display_config_hwservice', 'hal_graphics_composer_default')
DISPLAYFEATURE_ALLOWS = tuple(stub_cil(
    DISPLAYFEATURE_DOMAIN, 'Xiaomi displayfeature AIDL HAL (TB710FU, tb710fu-hyperos #97 #101)', DISPLAYFEATURE_CLIENTS, """\
(allow tb_displayfeature surfaceflinger_{v} (binder (call transfer)))
(allow tb_displayfeature system_server_{v} (binder (call transfer)))
(allow tb_displayfeature vndbinder_device_{v} (chr_file (ioctl read write getattr lock map open)))
(allow tb_displayfeature vndservicemanager_{v} (binder (call transfer)))
(allow vndservicemanager_{v} tb_displayfeature (binder (transfer)))
(allow vndservicemanager_{v} tb_displayfeature (dir (search)))
(allow vndservicemanager_{v} tb_displayfeature (file (read open)))
(allow vndservicemanager_{v} tb_displayfeature (process (getattr)))
(allow tb_displayfeature vendor_qdisplay_service (service_manager (find)))
(allow tb_displayfeature hwbinder_device_{v} (chr_file (ioctl read write getattr lock map open)))
(allow tb_displayfeature hwservicemanager_{v} (binder (call transfer)))
(allow hwservicemanager_{v} tb_displayfeature (binder (transfer)))
(allow hwservicemanager_{v} tb_displayfeature (dir (search)))
(allow hwservicemanager_{v} tb_displayfeature (file (read open)))
(allow hwservicemanager_{v} tb_displayfeature (process (getattr)))
(allow tb_displayfeature vendor_hal_display_config_hwservice (hwservice_manager (find)))
(allow tb_displayfeature hal_graphics_composer_default (binder (call transfer)))
(allow hal_graphics_composer_default tb_displayfeature (binder (call transfer)))
(allow tb_displayfeature hal_graphics_composer_default (fd (use)))
(allow hal_graphics_composer_default tb_displayfeature (fd (use)))
(allow tb_displayfeature boot_status_prop_{v} (file (read getattr map open)))
(allow tb_displayfeature vendor_display_prop (file (read getattr map open)))
(allow tb_displayfeature vendor_display_prop (property_service (set)))
(allow tb_displayfeature property_socket_{v} (sock_file (write)))
(allow tb_displayfeature init_{v} (unix_stream_socket (connectto)))
(allow tb_displayfeature mnt_vendor_file_{v} (dir (read getattr open search)))
(allow tb_displayfeature vendor_persist_display_file (dir (read getattr open search)))
(allow tb_displayfeature vendor_persist_display_file (file (read getattr map open)))
(allow tb_displayfeature vendor_display_vendor_data_file (dir (ioctl read write create getattr setattr open add_name remove_name search)))
(allow tb_displayfeature vendor_display_vendor_data_file (file (ioctl read write create getattr setattr append map unlink rename open)))
(dontaudit tb_displayfeature persist_debug_prop_{v} (file (read)))
(dontaudit tb_displayfeature default_prop_{v} (file (read)))
""").splitlines())


def _latest_xiaomi():
    c = sorted(glob.glob(os.path.join(WORK, 'xiaomi', '*', 'xiaomi.json')), key=os.path.getmtime)
    return os.path.dirname(c[-1]) if c else None


def _extract_erofs(img, dest):
    exe = shutil.which('fsck.erofs')
    if not exe:
        raise SourceError('没有 fsck.erofs（erofs-utils）')
    p = subprocess.run([exe, f'--extract={dest}', img], capture_output=True, text=True, errors='replace')
    if p.returncode != 0:
        raise SourceError(f'fsck.erofs 解包 {os.path.basename(img)} 失败：{(p.stdout + p.stderr)[-400:]}')


def _elf_dynamic_strings(data):
    """Yield (file offset, string) for each NUL-terminated string in the ELF dynamic string table."""
    if len(data) < 64 or data[:4] != b'\x7fELF' or data[4] != 2 or data[5] != 1:
        return
    try:
        e_phoff, = struct.unpack_from('<Q', data, 32)
        e_phentsize, e_phnum = struct.unpack_from('<HH', data, 54)
        loads, dyn = [], None
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + 56 > len(data):
                return
            p_type, = struct.unpack_from('<I', data, off)
            p_offset, p_vaddr, _, p_filesz, _, _ = struct.unpack_from('<QQQQQQ', data, off + 8)
            if p_type == 1:
                loads.append((p_vaddr, p_offset, p_filesz))
            elif p_type == 2:
                dyn = (p_offset, p_filesz)
        if not dyn:
            return
        strtab = strsz = None
        doff, dsize = dyn
        for off in range(doff, min(doff + dsize, len(data)) - 15, 16):
            tag, val = struct.unpack_from('<QQ', data, off)
            if tag == 5:
                strtab = val
            elif tag == 10:
                strsz = val
        if strtab is None or strsz is None:
            return
        soff = None
        for vaddr, poff, psize in loads:
            if vaddr <= strtab < vaddr + psize:
                soff = poff + (strtab - vaddr)
                break
        if soff is None:
            return
        end = min(soff + strsz, len(data))
        i = soff
        while i < end:
            j = data.find(b'\0', i, end)
            if j < 0:
                break
            yield i, data[i:j]
            i = j + 1
    except struct.error:
        return


def _rewrite_libcxx(data):
    """Rewrite ELF dynamic strings libc++.so -> libcxx.so (equal length), verifying the original."""
    old, new = b'libc++.so\0', b'libcxx.so\0'
    if old not in data:
        return data, 0
    buf = bytearray(data)
    changed = 0
    for off, s in _elf_dynamic_strings(data):
        if s == old[:-1]:
            if buf[off:off + len(old)] != old:
                raise SourceError('ELF 动态字符串和预期不一致')
            buf[off:off + len(old)] = new
            changed += 1
    if changed == 0:
        raise SourceError('ELF 里有 libc++.so 但动态字符串表里没找到')
    return bytes(buf), changed


def displayfeature_xiaomi():
    """The imported Xiaomi package the displayfeature HAL is taken from: the latest one, like framework's default.
    package checks that framework used the same directory (vendor.json records it)."""
    return _latest_xiaomi()


def overlay_xiaomi_displayfeature(img, xdir):
    """Install the yupei displayfeature AIDL HAL into the Lenovo vendor image (#97).

    Inputs are extracted from the imported yupei vendor/odm images and checked against the recorded hashes for
    OS4.0.12.0.XPZCNXM. Every check (inputs, policy version and types, files and service not already there) runs
    before the first change; anything unexpected skips the HAL with a reason instead of aborting the build.
    Write errors still abort.
    """
    if not xdir:
        return {'skipped': '没有 import 过的小米底包'}
    source = os.path.realpath(xdir)
    info = json.load(open(os.path.join(xdir, 'xiaomi.json')))
    version = info.get('version')
    if version != DISPLAYFEATURE_VERSION:
        return {'skipped': f'小米版本 {version} 不是验证过的 {DISPLAYFEATURE_VERSION}', 'source': source}
    imgs = {'vendor': os.path.join(xdir, 'vendor.img'), 'odm': os.path.join(xdir, 'odm.img')}
    for part, img_path in imgs.items():
        if not os.path.exists(img_path):
            return {'skipped': f'小米底包里没有 {part}.img', 'source': source}

    # the Lenovo vendor side
    files = {}
    for path in ('/build.prop', SEPOLICY, PLAT_PUB, SEPOLICY_VERS, FILE_CONTEXTS, SERVICE_CONTEXTS, PROPERTY_CONTEXTS):
        files[path] = read_regular(img, path)
        if files[path] is None:
            return {'skipped': f'vendor 里没有 {path}', 'source': source}
    vers = files[SEPOLICY_VERS].strip().decode()
    if not re.fullmatch(r'\d+\.\d+|\d{6}', vers):
        return {'skipped': f'看不懂策略版本 {vers!r}', 'source': source}
    v = vers.replace('.', '_')
    declared = set(re.findall(rb'\(typeattribute (\S+)\)', files[PLAT_PUB]))
    missing = [f'{t}_{v}' for t in DISPLAYFEATURE_PLATFORM if f'{t}_{v}'.encode() not in declared]
    names = set(re.findall(rb'\((?:type|typeattribute) (\S+)\)', files[SEPOLICY]))
    missing += [t for t in DISPLAYFEATURE_VENDOR_TYPES if t.encode() not in names]
    if missing:
        return {'skipped': '策略里没有 ' + '、'.join(missing), 'source': source}
    d = DISPLAYFEATURE_DOMAIN
    if names & {t.encode() for t in (d, d + '_exec', d + '_service')}:
        return {'skipped': f'vendor 策略里已有 {d} 同名类型', 'source': source}
    instance = DISPLAYFEATURE_SERVICE_CONTEXTS[0].split()[0]
    if instance.encode() in files[SERVICE_CONTEXTS]:
        return {'skipped': f'vendor 已经有 {instance} 的服务上下文', 'source': source}
    rc_path = '/etc/init/vendor.xiaomi.hardware.displayfeature_aidl-service.rc'
    for dest in [f[3] for f in DISPLAYFEATURE_FILES] + [rc_path]:
        if debugfs(img, f'stat {dest}', missing_ok=dest) is not None:
            return {'skipped': f'vendor 里已有 {dest}', 'source': source}
        parent = os.path.dirname(dest)
        if debugfs(img, f'stat {parent}', missing_ok=parent) is None:
            return {'skipped': f'vendor 里没有目录 {parent}', 'source': source}
    # build.prop by key: add the missing ones, keep (and report) a different value already there
    have = {}
    for line in files['/build.prop'].decode('utf-8', 'surrogateescape').splitlines():
        k, eq, val = line.partition('=')
        if eq and not k.lstrip().startswith('#'):
            have[k.strip()] = val.strip()
    props_added, props_kept = [], []
    for line in DISPLAYFEATURE_PROPS:
        k, _, val = line.partition('=')
        if k not in have:
            props_added.append(line)
        elif have[k] != val:
            props_kept.append(f'{k}={have[k]}（没改成 {val}）')

    with tempfile.TemporaryDirectory(prefix='.displayfeature-', dir=WORK) as t:
        roots = {}
        for part, img_path in imgs.items():
            roots[part] = os.path.join(t, part)
            os.makedirs(roots[part])
            try:
                _extract_erofs(img_path, roots[part])
            except SourceError as e:
                return {'skipped': str(e), 'source': source}
        pending = []
        for part, src, src_sha, dest, dest_sha in DISPLAYFEATURE_FILES:
            path = os.path.join(roots[part], src.lstrip('/'))
            if not os.path.isfile(path):
                return {'skipped': f'{part}:{src} 不存在', 'source': source}
            data = open(path, 'rb').read()
            got = hashlib.sha256(data).hexdigest()
            if got != src_sha:
                return {'skipped': f'{part}:{src} sha256 不匹配（{got[:12]}…，预期 {src_sha[:12]}…）', 'source': source}
            out, needed = _rewrite_libcxx(data)
            got = hashlib.sha256(out).hexdigest()
            if got != dest_sha:
                return {'skipped': f'{dest} 改写后 sha256 不匹配（{got[:12]}…，预期 {dest_sha[:12]}…）', 'source': source}
            pending.append((dest, out, needed))

    # all checks passed: write
    for dest, out, _ in pending:
        if dest.startswith('/bin/hw/'):
            mode, uid, gid, label = 0o755, 0, 2000, f'u:object_r:{DISPLAYFEATURE_DOMAIN}_exec:s0'
        elif dest.startswith('/etc/'):
            mode, uid, gid, label = 0o644, 0, 0, 'u:object_r:vendor_configs_file:s0'
        else:
            mode, uid, gid, label = 0o644, 0, 0, 'u:object_r:vendor_file:s0'
        add_file(img, dest, out, mode, uid, gid, label)
    add_file(img, rc_path, DISPLAYFEATURE_RC, 0o644, 0, 0, 'u:object_r:vendor_configs_file:s0')
    added = {}
    for path, lines in ((FILE_CONTEXTS, DISPLAYFEATURE_FILE_CONTEXTS), (SERVICE_CONTEXTS, DISPLAYFEATURE_SERVICE_CONTEXTS),
                        (PROPERTY_CONTEXTS, DISPLAYFEATURE_PROPERTY_CONTEXTS), ('/build.prop', props_added),
                        (SEPOLICY, [a.replace('{v}', v) for a in DISPLAYFEATURE_ALLOWS])):
        original = read_regular(img, path)
        present = {l.strip() for l in original.decode('utf-8', 'surrogateescape').splitlines()}
        add = [l for l in lines if l.strip() not in present]
        if add:
            replace_file(img, path, original + (b'' if original.endswith(b'\n') else b'\n')
                         + ''.join(f'{l}\n' for l in add).encode())
        added[path] = add
    out_files = [{'path': dest, 'bytes': len(out), 'sha256': hashlib.sha256(out).hexdigest(), 'needed_rewritten': needed}
                 for dest, out, needed in pending]
    out_files.append({'path': rc_path, 'bytes': len(DISPLAYFEATURE_RC), 'sha256': hashlib.sha256(DISPLAYFEATURE_RC).hexdigest()})
    return {'source': source, 'version': version, 'sepolicy_version': vers, 'files': out_files,
            'file_contexts_added': added[FILE_CONTEXTS], 'service_contexts_added': added[SERVICE_CONTEXTS],
            'property_contexts_added': added[PROPERTY_CONTEXTS], 'props_added': added['/build.prop'],
            'props_kept': props_kept, 'allows_added': added[SEPOLICY]}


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


def read_regular(img, path):
    """Content of a regular file in the image, None when it does not exist."""
    info = debugfs(img, f'stat {path}', missing_ok=path)
    if info is None:
        return None
    inode = re.search(r'(?m)^Inode:\s+\d+\s+Type:\s+(\S+)', info)
    if not inode:
        raise SourceError(f'debugfs 无法读取 {path} 的 inode 类型')
    if inode.group(1) != 'regular':
        raise SourceError(f'{path} 不是普通文件')
    with tempfile.TemporaryDirectory() as tmp:
        local = os.path.join(tmp, 'f')
        debugfs(img, f'dump {path} {local}')
        with open(local, 'rb') as f:
            return f.read()


def add_file(img, path, data, mode, uid, gid, label):
    """Create a new file inside an ext4 image with the given mode, owner and SELinux label."""
    with tempfile.TemporaryDirectory() as t:
        new, ea = os.path.join(t, 'new'), os.path.join(t, 'ea')
        with open(new, 'wb') as f:
            f.write(data)
        with open(ea, 'wb') as f:
            f.write(label.encode() + b'\0')
        debugfs(img, f'write {new} {path}', f'sif {path} mode 0{0o100000 | mode:o}', f'sif {path} uid {uid}',
                f'sif {path} gid {gid}', f'ea_set -f {ea} {path} security.selinux', write=True)
        st = debugfs(img, f'stat {path}')
        ea2 = os.path.join(t, 'ea2')
        debugfs(img, f'ea_get -f {ea2} {path} security.selinux')
        with open(ea2, 'rb') as f:
            got_label = f.read()
    got = (int(re.search(r'Mode:\s+0?([0-7]+)', st).group(1), 8), int(re.search(r'User:\s+(\d+)', st).group(1)),
           int(re.search(r'Group:\s+(\d+)', st).group(1)), got_label.rstrip(b'\0'))
    if got != (mode, uid, gid, label.encode()) or read_regular(img, path) != data:
        raise SourceError(f'{path}: 新建文件不对 {got[:3]}')


def stub_binary(stub):
    """The checked-in stub and its pinned sha256 (tools/<name>/<name>.sha256)."""
    path = os.path.join(TOOLS, stub['name'], stub['name'])
    with open(path + '.sha256') as f:
        want = f.read().split()[0]
    with open(path, 'rb') as f:
        data = f.read()
    if hashlib.sha256(data).hexdigest() != want:
        raise SourceError(f'{path} 的 sha256 和 {stub["name"]}.sha256 不一致')
    return data, want


def apply_stub(img, stub):
    """Add one small vendor AIDL service (see STUBS). Every check runs before the first change; a vendor that
    already has the service, its files, types or properties is left alone with the reason."""
    files = {}
    for path in ('/build.prop', SEPOLICY, PLAT_PUB, SEPOLICY_VERS, FILE_CONTEXTS, SERVICE_CONTEXTS,
                 PROPERTY_CONTEXTS):
        files[path] = read_regular(img, path)
        if files[path] is None:
            return f'跳过：没有 {path}'
    props = [line.partition(b'=') for line in files['/build.prop'].splitlines()]
    if [v.strip() for k, _, v in props if k.strip() == b'ro.product.vendor.device'] != [b'TB710FU']:
        return '跳过：vendor 机型不匹配或不唯一'
    if stub['instance'].encode() in files[SERVICE_CONTEXTS]:
        return f'跳过：vendor 已经有 {stub["instance"]} 的服务上下文'
    for path in (stub['bin'], stub['rc'], stub['vintf']):
        if debugfs(img, f'stat {path}', missing_ok=path) is not None:
            return f'跳过：已有 {path}'
    domain = stub['domain']
    names = set(re.findall(rb'\((?:type|typeattribute) (\S+)\)', files[SEPOLICY]))
    if names & {t.encode() for t in (domain, domain + '_exec', domain + '_service')}:
        return '跳过：vendor 策略里已有同名类型'
    vers = files[SEPOLICY_VERS].strip().decode()
    if not re.fullmatch(r'\d+\.\d+|\d{6}', vers):
        return f'跳过：看不懂策略版本 {vers!r}'
    v = vers.replace('.', '_')
    declared = set(re.findall(rb'\(typeattribute (\S+)\)', files[PLAT_PUB]))
    missing = [f'{t}_{v}' for t in stub['platform'] if f'{t}_{v}'.encode() not in declared]
    if missing:
        return '跳过：平台策略里没有 ' + '、'.join(missing)
    rules = [line.split() for line in files[PROPERTY_CONTEXTS].splitlines()
             if line.strip() and not line.lstrip().startswith(b'#')]
    for key, _, ptype, _ in stub['props']:
        if any(k.strip() == key for k, _, _ in props):
            return f'跳过：vendor build.prop 已经有 {key.decode()}'
        if ptype not in names:
            return f'跳过：vendor 策略里没有属性类型 {ptype.decode()}'
        for rule in rules:
            # an exact rule for this key, or a more specific prefix than ro.vendor. that would win over ours
            if rule[0] == key or (key.startswith(rule[0]) and rule[0] != b'ro.vendor.' and rule[2:3] != [b'exact']):
                return f'跳过：{key.decode()} 已有属性映射 {rule[0].decode()}'

    data, sha = stub_binary(stub)
    add_file(img, stub['bin'], data, 0o755, 0, 2000, f'u:object_r:{domain}_exec:s0')
    add_file(img, stub['rc'], stub['rc_text'], 0o644, 0, 0, 'u:object_r:vendor_configs_file:s0')
    add_file(img, stub['vintf'], stub['vintf_text'], 0o644, 0, 0, 'u:object_r:vendor_configs_file:s0')
    adds = [(FILE_CONTEXTS, stub['file_context'].encode()),
            (SERVICE_CONTEXTS, f'{stub["instance"]}    u:object_r:{domain}_service:s0'.encode()),
            (SEPOLICY, stub['cil'].replace('{v}', v).encode())]
    for key, value, ptype, kind in stub['props']:
        adds += [('/build.prop', key + b'=' + value), (PROPERTY_CONTEXTS, b' '.join((key, b'u:object_r:' + ptype + b':s0', b'exact', kind)))]
    for path, add in adds:
        original = read_regular(img, path)
        newline = b'' if original.endswith(b'\n') else b'\n'
        replace_file(img, path, original + newline + add + (b'' if add.endswith(b'\n') else b'\n'))
    extra = ''.join('、' + k.decode() + '=' + val.decode() for k, val, _, _ in stub['props'])
    return f'已应用：{stub["bin"]}（sha256 {sha[:16]}…）、rc、VINTF、SELinux（策略版本 {vers}）{extra}'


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


def edit_vendor(src, dest, product=None):
    """Add EROFS fstab entries and apply matching pen and refresh configurations; product = the Lenovo product image
    the brightness map is read from (#134)."""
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
    mtd_status = apply_stub(dest, MTD)
    touch_status = apply_stub(dest, TOUCH)
    brightness_status = brightness.apply(dest, product) if product else '跳过：没给联想 product'
    df = overlay_xiaomi_displayfeature(dest, displayfeature_xiaomi())
    if not fsck_clean(dest):
        raise SourceError('vendor: 改完后 e2fsck 检查不干净')
    run(resize, '-M', dest)
    normalize_ext4(dest)                            # last write: the image is the same on every platform (#106)
    if not fsck_clean(dest):
        raise SourceError('vendor: 收缩后 e2fsck 检查不干净')
    return {'file': FSTAB, 'erofs_added': added, 'pen_hid': pen_status, 'refresh_switch': refresh_status,
            'mtd_stub': mtd_status, 'touch_stub': touch_status, 'brightness_map': brightness_status,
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
    change = edit_vendor(os.path.join(lenovo_dir, 'vendor.img'), os.path.join(out, 'vendor.img'),
                         os.path.join(lenovo_dir, 'product.img'))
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
        if 'mtd_stub' in c:
            print(f'vendor 查找设备空 IMTService：{c["mtd_stub"]}')
        if 'touch_stub' in c:
            print(f'vendor 双击亮屏 ITouchFeature：{c["touch_stub"]}')
        if 'brightness_map' in c:
            print(f'vendor 亮度映射 overlay：{c["brightness_map"]}')
        df = c.get('displayfeature')
        if df and df.get('skipped'):
            print(f'vendor displayfeature：跳过（{df["skipped"]}）')
        elif df:
            print(f'vendor displayfeature：{len(df["files"])} 个文件（{sum(f["bytes"] for f in df["files"]) / 2**20:.1f} MiB），'
                  f'文件上下文 +{len(df["file_contexts_added"])}，服务上下文 +{len(df["service_contexts_added"])}，'
                  f'属性上下文 +{len(df["property_contexts_added"])}，显示属性 +{len(df["props_added"])}，'
                  f'SELinux allow +{len(df["allows_added"])}（来自 {df["source"]}）')
            for k in df.get('props_kept', []):
                print(f'  ⚠ vendor build.prop 已有不同的值，保留原值：{k}')
        else:
            print('vendor displayfeature：跳过（没有小米底包）')
    print(f'\n✅ {out}')
    return True
