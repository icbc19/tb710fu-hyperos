"""Patch miui-services.jar so the Xiaomi eye-care switch also drives the AOSP night display (#122).

The HyperOS displayfeature eye care needs the Xiaomi display kernel nodes and panel LUTs, which the Lenovo
vendor/kernel does not have. The Settings entries (screen_paper_mode / advanced_screen_paper_mode) keep their
Xiaomi UI; this patch makes DisplayFeatureManagerService mirror the blue-light filter into the AOSP night display
through ColorDisplayManager (ColorDisplayService applies it through the Lenovo display HAL). The level (50..255)
is mapped linearly onto the device's own night display range (config_nightDisplayColorTemperatureMax..Min,
read at run time), so the left end of the slider is the least warm tint the device allows.

Like the Xiaomi Camera patch, only the dex files go through apktool (no new tool); the jar is the original one
entry by entry with only the patched dex replaced (stored), then zipalign. The jar is not signed.
When the anchors are missing or not unique (another Xiaomi version) nothing is patched and the jar stays as it is:
eye care is an extra, the build goes on and framework.json says why it was skipped.
"""
import hashlib, os, re, shutil, zipfile

from . import miuicamera
from .sources import SourceError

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



class Skip(Exception):
    """The anchors are not there: leave the jar as it is."""


def patch_smali(smali):
    """Insert the helper and its two call sites; return the new text. Skip when an anchor is missing or ambiguous."""
    if MARK in smali:
        raise Skip('已经有补丁标记')
    anchor = '.method private updatePaperMode(ZZ)V'
    if smali.count(anchor) != 1:
        raise Skip(f'{anchor} 有 {smali.count(anchor)} 处（应为 1）')
    calls = []
    for call in ('setScreenEyeCare(ZZ)V', 'setScreenEyeCareV4(ZZ)V'):
        old = f'    invoke-direct {{p0, p1, p2}}, Lcom/android/server/display/DisplayFeatureManagerService;->{call}\n'
        if smali.count(old) != 1:
            raise Skip(f'{call} 的调用点有 {smali.count(old)} 处（应为 1）')
        calls.append(old)
    smali = smali.replace(anchor, HELPER + anchor, 1)
    for old in calls:
        smali = smali.replace(old, old + '    invoke-direct {p0}, Lcom/android/server/display/DisplayFeatureManagerService;'
                              '->tb710fuSyncAospNightDisplay()V\n', 1)
    return smali


def build(jar, out_jar, work):
    """Patched copy of jar at out_jar; returns what happened (for framework.json). out_jar is only written when
    patched. The work directory is removed afterwards, also on failure."""
    src_sha = hashlib.sha256(open(jar, 'rb').read()).hexdigest()
    res = {'patched': False, 'source_sha256': src_sha}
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
        try:
            text = patch_smali(open(cls, encoding='utf-8').read())
        except Skip as e:
            res['reason'] = str(e)
            return res
        open(cls, 'w', encoding='utf-8').write(text)
        rebuilt = os.path.join(work, 'rebuilt.jar')
        miuicamera.run([t['apktool'], 'b', '-o', rebuilt, dec], 'apktool 重新打包 miui-services 的 dex')
        dex = miuicamera._dex_of(hits[0])
        with zipfile.ZipFile(rebuilt) as r:
            new = r.read(dex)
        if MARK.encode() not in new:
            raise SourceError('miui-services：重新打包后的 dex 里没有补丁标记')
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
