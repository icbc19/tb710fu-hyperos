"""Patch miui-services.jar so the Xiaomi eye-care switch also drives AOSP night display.

The HyperOS displayfeature eye care needs the Xiaomi display kernel nodes and panel LUTs,
which the Lenovo vendor/kernel does not have. The Settings entries
(screen_paper_mode / advanced_screen_paper_mode) keep their Xiaomi UI, but this patch makes
DisplayFeatureManagerService mirror the blue-light filter into the AOSP night display through
ColorDisplayManager (ColorDisplayService applies it through the Lenovo display HAL).

The jar itself is not signed; only classes.dex is replaced. The patched method is inserted
with stable anchors and refused when the anchor is missing or ambiguous.
"""
import hashlib, os, shutil, subprocess, tempfile, zipfile

from .sources import WORK, SourceError

MARK = 'tb710fuSyncAospNightDisplay'
CLASS = 'com/android/server/display/DisplayFeatureManagerService.smali'
HELPER = '''

.method private tb710fuSyncAospNightDisplay()V
    .locals 6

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
    mul-int/lit8 v1, v1, 0x13
    const/16 v2, 0x1964
    sub-int/2addr v2, v1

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

PATCH_ID = hashlib.sha256((CLASS + MARK + HELPER).encode()).hexdigest()[:16]


def _tool(name):
    p = shutil.which(name)
    if not p:
        raise SourceError(f'找不到 {name}：框架侧护眼补丁需要 baksmali/smali（Android SDK / smali 工具）')
    return p


def _run(cmd, what):
    p = subprocess.run(cmd, capture_output=True, text=True, errors='replace')
    if p.returncode:
        raise SourceError(f'{what} 失败：{(p.stdout + p.stderr)[-500:]}')
    return p


def patch_java(smali):
    """Insert the helper and its two call sites; return (text, changed)."""
    if MARK in smali:
        return smali, False
    anchor = '.method private updatePaperMode(ZZ)V'
    if smali.count(anchor) != 1:
        raise SourceError(f'miui-services：{anchor} 不唯一，拒绝打补丁')
    smali = smali.replace(anchor, HELPER + anchor, 1)
    for call in ('setScreenEyeCare(ZZ)V', 'setScreenEyeCareV4(ZZ)V'):
        old = f'    invoke-direct {{p0, p1, p2}}, Lcom/android/server/display/DisplayFeatureManagerService;->{call}\n'
        if smali.count(old) != 1:
            raise SourceError(f'miui-services：{call} 的调用点不唯一，拒绝打补丁')
        smali = smali.replace(old, old + '    invoke-direct {p0}, Lcom/android/server/display/DisplayFeatureManagerService;->tb710fuSyncAospNightDisplay()V\n', 1)
    return smali, True


def build(src, out):
    """Patch classes.dex inside a copy of miui-services.jar."""
    src_sha = hashlib.sha256(open(src, 'rb').read()).hexdigest()
    cache = os.path.join(WORK, 'build', f'miui-services-{src_sha[:16]}-{PATCH_ID}.jar')
    if os.path.exists(cache):
        shutil.copyfile(cache, out)
        return {'patched': True, 'reason': '复用已打的补丁', 'source_sha256': src_sha,
                'output_sha256': hashlib.sha256(open(out, 'rb').read()).hexdigest()}
    with zipfile.ZipFile(src) as z:
        infos = z.infolist()
        dex_info = next((i for i in infos if i.filename == 'classes.dex'), None)
        if dex_info is None:
            raise SourceError('miui-services.jar 里没有 classes.dex')
        dex = z.read('classes.dex')
        others = [(i, z.read(i.filename)) for i in infos if i.filename != 'classes.dex']
    if MARK.encode() in dex:
        shutil.copyfile(src, out)
        return {'patched': False, 'reason': '已经打过补丁', 'source_sha256': src_sha,
                'output_sha256': hashlib.sha256(open(out, 'rb').read()).hexdigest()}
    with tempfile.TemporaryDirectory() as t:
        dex_path = os.path.join(t, 'classes.dex')
        open(dex_path, 'wb').write(dex)
        smali_dir = os.path.join(t, 'smali')
        _run([_tool('baksmali'), 'd', '-o', smali_dir, dex_path], 'baksmali 解包 miui-services')
        cls = os.path.join(smali_dir, CLASS)
        if not os.path.exists(cls):
            raise SourceError(f'miui-services 里没有 {CLASS}')
        text = open(cls, encoding='utf-8').read()
        text, changed = patch_java(text)
        if not changed:
            shutil.copyfile(src, out)
            return {'patched': False, 'reason': '已经打过补丁', 'source_sha256': src_sha,
                    'output_sha256': hashlib.sha256(open(out, 'rb').read()).hexdigest()}
        open(cls, 'w', encoding='utf-8').write(text)
        new_dex = os.path.join(t, 'new.dex')
        _run([_tool('smali'), 'a', smali_dir, '-o', new_dex], 'smali 重打包 miui-services')
        nd = open(new_dex, 'rb').read()
        if MARK.encode() not in nd:
            raise SourceError('miui-services：重打包后的 dex 里没有补丁标记')
        with zipfile.ZipFile(out, 'w') as z:
            for info, data in others:
                z.writestr(info, data)
            zi = zipfile.ZipInfo('classes.dex', date_time=dex_info.date_time)
            zi.compress_type = zipfile.ZIP_STORED
            zi.external_attr = dex_info.external_attr
            z.writestr(zi, nd)
    os.makedirs(os.path.dirname(cache), exist_ok=True)
    tmp = cache + '.tmp'
    shutil.copyfile(out, tmp)
    os.replace(tmp, cache)
    return {'patched': True, 'source_sha256': src_sha,
            'output_sha256': hashlib.sha256(open(out, 'rb').read()).hexdigest()}
