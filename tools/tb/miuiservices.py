"""Patch miui-services.jar so the Xiaomi display settings drive the AOSP color pipeline instead of the missing
Xiaomi display kernel nodes: eye care → AOSP night display (#122), color temperature → a white-point matrix (#139).

The HyperOS displayfeature eye care needs the Xiaomi display kernel nodes and panel LUTs, which the Lenovo
vendor/kernel does not have. The Settings entries (screen_paper_mode / advanced_screen_paper_mode) keep their
Xiaomi UI; this patch makes DisplayFeatureManagerService mirror the blue-light filter into the AOSP night display
through ColorDisplayManager (ColorDisplayService applies it through the Lenovo display HAL). The level (50..255)
is mapped linearly onto the device's own night display range (config_nightDisplayColorTemperatureMax..Min,
read at run time), so the left end of the slider is the least warm tint the device allows.

The mirror only runs once DisplayFeatureManagerService has seen PHASE_BOOT_COMPLETED, and runs once there: at
PHASE_SYSTEM_SERVICES_READY the first user has not been started yet, ColorDisplayService still has
mCurrentUser = UserHandle.USER_NULL, and writing the night display settings for that user throws
IllegalArgumentException ("Call does not support special user #-10000") in system_server — a reboot loop when
eye care was enabled. The boot-completed hook covers the "eye care was already on" case.

Like the Xiaomi Camera patch, only the dex files go through apktool (no new tool); the jar is the original one
entry by entry with only the patched dex replaced (stored), then zipalign. The jar is not signed.
Color style (色彩: 生动 / 专业原色) needs nothing here: the Xiaomi displayfeature HAL (#101) passes it to MI-SF as
display color setting 258 / 257, which the Lenovo HWC applies (native gamut / color managed sRGB or P3).
Color temperature (screen_color_level 1 warm / 2 natural / 3 cool) goes through the Xiaomi display.mistcservice PCC,
which the Lenovo vendor does not have: it becomes a diagonal matrix at its own DisplayTransformManager level
(combined with night display and the rest by AOSP): a 6000 K / 7000 K Planckian white relative to 6500 K in linear
sRGB, normalized to max 1; natural removes it. The Xiaomi intelligent color temperature switch (needs a color
sensor) is not handled.
Each patch is independent: when its anchors are missing or not unique (another Xiaomi version) it is skipped and the
others still apply; with none applied the jar stays as it is. framework.json says what was skipped and why.
"""
import hashlib, os, re, shutil, zipfile

from . import miuicamera
from .sources import SourceError

MARK = 'tb710fuSyncAospNightDisplay'
COLOR_MARK = 'tb710fuSyncColorTemperature'
COLOR_LEVEL = 0x7f        # DisplayTransformManager level of the color temperature matrix (AOSP uses 100..300)
CLASS = 'com/android/server/display/DisplayFeatureManagerService.smali'
HELPER = '''

.method private tb710fuSyncAospNightDisplay()V
    .locals 6

    # Before PHASE_BOOT_COMPLETED ColorDisplayService has no current user yet and writes as USER_NULL, which
    # SettingsProvider rejects (IllegalArgumentException) and takes system_server down with it.
    iget-boolean v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mBootCompleted:Z
    if-nez v0, :cond_tb_booted
    return-void
    :cond_tb_booted

    iget-object v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mResolver:Landroid/content/ContentResolver;

    const-string v1, "screen_paper_mode_enabled"
    const/4 v2, 0x0
    const/4 v3, -0x2
    invoke-static {v0, v1, v2, v3}, Landroid/provider/Settings$System;->getIntForUser(Landroid/content/ContentResolver;Ljava/lang/String;II)I
    move-result v0

    if-eqz v0, :cond_tb_off

    iget-object v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mResolver:Landroid/content/ContentResolver;
    const-string v1, "screen_paper_texture_level"
    const/4 v2, -0x1
    const/4 v3, -0x2
    invoke-static {v0, v1, v2, v3}, Landroid/provider/Settings$System;->getIntForUser(Landroid/content/ContentResolver;Ljava/lang/String;II)I
    move-result v1
    if-gez v1, :cond_tb_level
    const-string v2, "screen_paper_texture_level_classic"
    const/4 v4, -0x1
    invoke-static {v0, v2, v4, v3}, Landroid/provider/Settings$System;->getIntForUser(Landroid/content/ContentResolver;Ljava/lang/String;II)I
    move-result v1
    :cond_tb_level
    if-gez v1, :cond_tb_level2
    const/16 v1, 0x5b
    :cond_tb_level2
    const/16 v2, 0x32
    if-ge v1, v2, :cond_tb_min
    move v1, v2
    :cond_tb_min
    const/16 v2, 0xff
    if-le v1, v2, :cond_tb_max
    move v1, v2
    :cond_tb_max
    add-int/lit8 v1, v1, -0x32

    iget-object v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mContext:Landroid/content/Context;
    invoke-static {v0}, Landroid/hardware/display/ColorDisplayManager;->getMinimumColorTemperature(Landroid/content/Context;)I
    move-result v4
    invoke-static {v0}, Landroid/hardware/display/ColorDisplayManager;->getMaximumColorTemperature(Landroid/content/Context;)I
    move-result v5
    sub-int v3, v5, v4
    mul-int/2addr v3, v1
    div-int/lit16 v3, v3, 0xcd
    sub-int v2, v5, v3

    iget-object v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mContext:Landroid/content/Context;
    const-class v1, Landroid/hardware/display/ColorDisplayManager;
    invoke-virtual {v0, v1}, Landroid/content/Context;->getSystemService(Ljava/lang/Class;)Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Landroid/hardware/display/ColorDisplayManager;
    const/4 v1, 0x1
    invoke-virtual {v0, v1}, Landroid/hardware/display/ColorDisplayManager;->setNightDisplayActivated(Z)Z
    invoke-virtual {v0, v2}, Landroid/hardware/display/ColorDisplayManager;->setNightDisplayColorTemperature(I)Z

    return-void

    :cond_tb_off
    iget-object v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mContext:Landroid/content/Context;
    const-class v1, Landroid/hardware/display/ColorDisplayManager;
    invoke-virtual {v0, v1}, Landroid/content/Context;->getSystemService(Ljava/lang/Class;)Ljava/lang/Object;
    move-result-object v0
    check-cast v0, Landroid/hardware/display/ColorDisplayManager;
    const/4 v1, 0x0
    invoke-virtual {v0, v1}, Landroid/hardware/display/ColorDisplayManager;->setNightDisplayActivated(Z)Z
    return-void
.end method

'''


COLOR_HELPER = '''

.method private tb710fuSyncColorTemperature()V
    .locals 6

    iget v0, p0, Lcom/android/server/display/DisplayFeatureManagerService;->mColorSchemeCTLevel:I
    const/4 v5, 0x0
    const/4 v2, 0x1
    if-ne v0, v2, :cond_tb_ct_3
    const/16 v2, 0x10
    new-array v5, v2, [F
    fill-array-data v5, :array_tb_warm
    goto :goto_tb_ct
    :cond_tb_ct_3
    const/4 v2, 0x3
    if-ne v0, v2, :goto_tb_ct
    const/16 v2, 0x10
    new-array v5, v2, [F
    fill-array-data v5, :array_tb_cool
    :goto_tb_ct

    const-class v0, Lcom/android/server/display/color/DisplayTransformManager;
    invoke-static {v0}, Lcom/android/server/LocalServices;->getService(Ljava/lang/Class;)Ljava/lang/Object;
    move-result-object v0
    if-eqz v0, :cond_tb_end
    check-cast v0, Lcom/android/server/display/color/DisplayTransformManager;
    const/16 v1, {level}
    invoke-virtual {v0, v1, v5}, Lcom/android/server/display/color/DisplayTransformManager;->setColorMatrix(I[F)V
    :cond_tb_end
    return-void

    :array_tb_warm
    .array-data 4
        1.0f
        0.0f
        0.0f
        0.0f
        0.0f
        0.9535f
        0.0f
        0.0f
        0.0f
        0.0f
        0.8827f
        0.0f
        0.0f
        0.0f
        0.0f
        1.0f
    .end array-data

    :array_tb_cool
    .array-data 4
        0.8998f
        0.0f
        0.0f
        0.0f
        0.0f
        0.9366f
        0.0f
        0.0f
        0.0f
        0.0f
        1.0f
        0.0f
        0.0f
        0.0f
        0.0f
        1.0f
    .end array-data
.end method

'''.replace('{level}', hex(COLOR_LEVEL))


class Skip(Exception):
    """The anchors are not there: leave the jar as it is."""


SYNC_CALL = ('    invoke-direct {p0}, Lcom/android/server/display/DisplayFeatureManagerService;'
             '->tb710fuSyncAospNightDisplay()V\n')

# PHASE_BOOT_COMPLETED is the first point where the first user has been started, so ColorDisplayService knows which
# user to write for; sync there as well for a tablet that boots with eye care already enabled.
BOOT_COMPLETED_IPUT = re.compile(r'^    iput-boolean v\d+, p0, Lcom/android/server/display/'
                                 r'DisplayFeatureManagerService;->mBootCompleted:Z\n', re.M)


def patch_eyecare(smali):
    """Eye care → AOSP night display: the helper, its two call sites and the PHASE_BOOT_COMPLETED sync. Skip when
    an anchor is missing or ambiguous."""
    if MARK in smali:
        raise Skip('已经有补丁标记')
    anchor = '.method private updatePaperMode(ZZ)V'
    if smali.count(anchor) != 1:
        raise Skip(f'{anchor} 有 {smali.count(anchor)} 处（应为 1）')
    if '.field private mBootCompleted:Z' not in smali and '.field private final mBootCompleted:Z' not in smali:
        raise Skip('没有字段 mBootCompleted:Z')
    boots = BOOT_COMPLETED_IPUT.findall(smali)
    if len(boots) != 1:
        raise Skip(f'mBootCompleted 的赋值点有 {len(boots)} 处（应为 1）')
    calls = []
    for call in ('setScreenEyeCare(ZZ)V', 'setScreenEyeCareV4(ZZ)V'):
        old = f'    invoke-direct {{p0, p1, p2}}, Lcom/android/server/display/DisplayFeatureManagerService;->{call}\n'
        if smali.count(old) != 1:
            raise Skip(f'{call} 的调用点有 {smali.count(old)} 处（应为 1）')
        calls.append(old)
    smali = smali.replace(anchor, HELPER + anchor, 1)
    for old in calls:
        smali = smali.replace(old, old + SYNC_CALL, 1)
    return BOOT_COMPLETED_IPUT.sub(lambda m: m.group(0) + SYNC_CALL, smali)


COLOR_CALL = re.compile(r'^    invoke-direct \{p0, [pv]\d+\}, Lcom/android/server/display/DisplayFeatureManagerService;'
                        r'->handleScreenSchemeChange\(Z\)V\n', re.M)


def patch_color(smali):
    """Color temperature → AOSP matrix: the helper, called after every handleScreenSchemeChange (the settings
    observer, boot and user switch all go through it). Skip when an anchor is missing."""
    if COLOR_MARK in smali:
        raise Skip('已经有补丁标记')
    anchor = '.method private handleScreenSchemeChange(Z)V'
    if smali.count(anchor) != 1:
        raise Skip(f'{anchor} 有 {smali.count(anchor)} 处（应为 1）')
    for field in ('mColorSchemeCTLevel:I',):
        if f'.field private {field}' not in smali and f'.field private final {field}' not in smali:
            raise Skip(f'没有字段 {field}')
    if not COLOR_CALL.search(smali):
        raise Skip('找不到 handleScreenSchemeChange 的调用点')
    smali = smali.replace(anchor, COLOR_HELPER + anchor, 1)
    return COLOR_CALL.sub(lambda m: m.group(0) + '    invoke-direct {p0}, Lcom/android/server/display/'
                          'DisplayFeatureManagerService;->tb710fuSyncColorTemperature()V\n', smali)


PATCHES = (('eyecare', MARK, patch_eyecare), ('color', COLOR_MARK, patch_color))


def patch_smali(smali):
    """Apply every patch whose anchors are there; returns (text, applied names, {skipped name: reason})."""
    applied, skipped = [], {}
    for name, _, fn in PATCHES:
        try:
            smali = fn(smali)
            applied.append(name)
        except Skip as e:
            skipped[name] = str(e)
    return smali, applied, skipped


def build(jar, out_jar, work):
    """Patched copy of jar at out_jar; returns what happened (for framework.json). out_jar is only written when
    patched. The work directory is removed afterwards, also on failure."""
    src_sha = hashlib.sha256(open(jar, 'rb').read()).hexdigest()
    res = {'patched': False, 'source_sha256': src_sha, 'applied': [], 'skipped': {}}
    t = miuicamera.tools()
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work)
    try:
        with zipfile.ZipFile(jar) as z:
            names = z.namelist()
            if len(set(names)) != len(names):
                raise SourceError('miui-services.jar 里有重名的条目：不打补丁')
            dexes = [n for n in names if re.fullmatch(r'classes\d*\.dex', n)]
            dex_jar = os.path.join(work, 'dex-only.jar')
            with zipfile.ZipFile(dex_jar, 'w', zipfile.ZIP_DEFLATED) as d:
                for n in dexes:
                    d.writestr(n, z.read(n))
        dec = os.path.join(work, 'decoded')
        miuicamera.run([t['apktool'], 'd', '-r', '-f', '-o', dec, dex_jar], 'apktool 解包 miui-services 的 dex')
        hits = sorted(os.path.relpath(os.path.join(r, CLASS), dec) for r in
                      (os.path.join(dec, d) for d in os.listdir(dec) if d == 'smali' or d.startswith('smali_'))
                      if os.path.isfile(os.path.join(r, CLASS)))
        if len(hits) != 1:
            res['reason'] = f'{CLASS} 有 {len(hits)} 份（应为 1）'
            return res
        cls = os.path.join(dec, hits[0])
        text, res['applied'], res['skipped'] = patch_smali(open(cls, encoding='utf-8').read())
        if not res['applied']:
            res['reason'] = '；'.join(f'{k}：{v}' for k, v in res['skipped'].items())
            return res
        open(cls, 'w', encoding='utf-8').write(text)
        rebuilt = os.path.join(work, 'rebuilt.jar')
        miuicamera.run([t['apktool'], 'b', '-o', rebuilt, dec], 'apktool 重新打包 miui-services 的 dex')
        dex = miuicamera._dex_of(hits[0])
        with zipfile.ZipFile(rebuilt) as r:
            new = r.read(dex)
        for name, mark, _ in PATCHES:
            if name in res['applied'] and mark.encode() not in new:
                raise SourceError(f'miui-services：重新打包后的 dex 里没有 {name} 的补丁标记')
        unaligned = os.path.join(work, 'unaligned.jar')
        miuicamera.repack(jar, unaligned, {dex: new}, drop=None, label='miui-services')
        aligned = os.path.join(work, 'aligned.jar')
        miuicamera.run([t['zipalign'], '-f', '-p', '4', unaligned, aligned], 'zipalign')
        with zipfile.ZipFile(jar) as z, zipfile.ZipFile(aligned) as g:
            if g.namelist() != z.namelist() or g.testzip() is not None:
                raise SourceError('miui-services：重新打包后的条目和原 jar 对不上（或校验和不对）')
            changed = [n for n in names if z.getinfo(n).CRC != g.getinfo(n).CRC]
            if changed != [dex]:
                raise SourceError(f'miui-services：内容变了的条目是 {changed}，应只有 {dex}')
        shutil.copyfile(aligned, out_jar)
        res.update(patched=True, dex=dex, output_sha256=hashlib.sha256(open(out_jar, 'rb').read()).hexdigest(),
                   tools=miuicamera.versions(t))
        return res
    finally:
        shutil.rmtree(work, ignore_errors=True)
