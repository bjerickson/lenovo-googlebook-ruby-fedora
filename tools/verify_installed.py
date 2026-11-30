#!/usr/bin/env python3
"""Check that everything this project installs is present, current and active.

    python3 tools/verify_installed.py          # most checks
    sudo python3 tools/verify_installed.py     # also the root-only files (boot key, install record)

Read-only: it changes nothing, and prints the command that repairs each problem.
It covers install_fedora_ruby.py (boot, kernel hook, drivers, graphics), the audio,
sensor and fingerprint installers, and the optional services (glowbar,
auto-brightness, power mode, charge limit). Optional parts that were never
installed are listed, not counted as failures. Exit status 1 if anything failed.
"""
import filecmp
import grp
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lapis.common import ROOT
from tools.fedora import CALIBRATION
from tools.kernel_update_fedora import HOOK, HOOK_TEXT, INSTALL, KEY, LOADER_ENTRIES, STATE, old_rescue_images
from tools.update_installed import A, AUDIO, BASE, BOOT, DKMS, KIT, KIT_CONTENT, SENSORS, same_tree

FW = Path('/usr/lib/firmware/updates')
AUDIO_FW = ('tas2563RCA4.bin', 'tas2563_coef.bin', 'intel/sof-ipc4/ptl/ruby/sof-ptl.ri',
            'intel/sof-ipc4/ptl/ruby/sof-ptl-openmodules.ri', 'intel/sof-ipc4-tplg/ruby/sof-ptl-tas2563-rt5682.tplg',
            'intel/sof-ipc4-tplg/ruby/dax_param.bin')
SENSOR_FW = 'intel/ish/ish_ptl_62b0f067_6c687233.bin'
GLOWBAR = [
    (A / 'glowbar/ruby-glowbar.py', '/usr/local/libexec/ruby-glowbar', 0o755),
    (A / 'glowbar/ruby-glowbar.service', '/etc/systemd/user/ruby-glowbar.service', 0o644),
    (A / 'glowbar/90-ruby-glowbar.rules', '/etc/udev/rules.d/90-ruby-glowbar.rules', 0o644),
    (A / 'glowbar/ruby-glowbar.sleep', '/usr/lib/systemd/system-sleep/ruby-glowbar', 0o755),
]
AUTOBRIGHTNESS = [
    (A / 'autobrightness/ruby-autobrightness.py', '/usr/local/libexec/ruby-autobrightness', 0o755),
    (A / 'autobrightness/ruby-autobrightness.service', '/etc/systemd/user/ruby-autobrightness.service', 0o644),
]
POWER = [
    (A / 'power/ruby-power-mode', '/usr/local/libexec/ruby-power-mode', 0o755),
    (A / 'power/ruby-power-mode.service', '/etc/systemd/system/ruby-power-mode.service', 0o644),
    (A / 'power/90-ruby-power-mode.rules', '/etc/udev/rules.d/90-ruby-power-mode.rules', 0o644),
    (A / 'power/ruby-power-mode.sleep', '/usr/lib/systemd/system-sleep/ruby-power-mode', 0o755),
]
CHARGE = (A / 'udev/90-ruby-charge-limit.rules', '/etc/udev/rules.d/90-ruby-charge-limit.rules', 0o644)
UPDATE = 'sudo python3 tools/update_installed.py'
IS_ROOT = os.geteuid() == 0
USER = os.environ.get('SUDO_USER') if IS_ROOT else pwd.getpwuid(os.getuid()).pw_name
counts = dict(ok=0, FAIL=0, warn=0)


def say(kind, text, fix=None):
    if kind in counts:
        counts[kind] += 1
    print(f'  {kind:<5} {text}')
    if fix and kind != 'ok':
        print(f'          -> {fix}')


def check(ok, text, fix=None, problem=None, kind='FAIL'):
    """One line: `text` when it holds, else `problem` (or text) with the repair command."""
    say('ok' if ok else kind, text if ok or not problem else f'{text}: {problem}', fix)
    return bool(ok)


def out(cmd, user=False, stdin=None):
    """stdout of a command ('' if it fails to start); user=True runs it in the desktop user's session."""
    if user and IS_ROOT:
        if not USER or USER == 'root':
            return ''
        uid = pwd.getpwnam(USER).pw_uid
        cmd = ['runuser', '-u', USER, '--', 'env', f'XDG_RUNTIME_DIR=/run/user/{uid}',
               f'DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/{uid}/bus', *cmd]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, input=stdin).stdout.strip()
    except OSError:
        return ''


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def files(entries, fix):
    """Installed copies exist and match this checkout."""
    good = True
    for src, dest, mode in entries:
        dest = Path(dest)
        try:
            if not dest.is_file():
                problem = 'missing'
            elif not filecmp.cmp(src, dest, shallow=False):
                problem = 'differs from this checkout'
            elif mode & 0o111 and not dest.stat().st_mode & 0o111:
                problem = 'not executable'
            else:
                problem = None
        except OSError as e:
            problem = f'unreadable ({e.strerror})'
        good = check(problem is None, str(dest), fix, problem) and good
    return good


def modules():
    return {line.split()[0] for line in (read('/proc/modules') or '').splitlines()}


def loaded(*names, fix=None):
    have = modules()
    for name in names:
        check(name in have, f'module {name} loaded', fix, 'not loaded')


def unit(name, user=False, active=True, fix=None):
    """Enabled, and either running (active=True) or a oneshot whose last run succeeded."""
    ctl = ['systemctl', '--user'] if user else ['systemctl']
    if user and not USER:
        return say('skip', f'{name}: no desktop user to ask (run with sudo from your session, not as root)')
    label = f"{name} ({'user' if user else 'system'} service)"
    enabled = out(ctl + ['is-enabled', name], user)
    check(enabled == 'enabled', f'{label} enabled', fix, enabled or 'not found')
    state = out(ctl + ['show', name, '-p', 'ActiveState,Result', '--value'], user).split()
    if active:
        check(state[:1] == ['active'], f'{label} active', fix or f"journalctl {'--user ' if user else ''}-b -u {name}",
              ' / '.join(state) or 'unknown')
    else:
        check('failed' not in state and state[1:] == ['success'], f'{label} last run succeeded',
              f'journalctl -b -u {name}', ' / '.join(state) or 'unknown')


def kernels():
    """Installed kernels, oldest to newest."""
    names = [d.name for d in Path('/usr/lib/modules').iterdir() if (d / 'vmlinuz').is_file()]
    return out(['sort', '-V'], stdin='\n'.join(names)).split()


def dkms(package, fix):
    """Source matches the checkout, and the module is built for the running and newest kernels."""
    name, version = package.split('/')
    src = Path('/usr/src') / f'{name}-{version}'
    check(src.is_dir() and same_tree(DKMS_SOURCES[package], src), f'DKMS source {src}', fix,
          'differs from this checkout' if src.is_dir() else 'missing')
    status = out(['dkms', 'status', package])
    built = {line.split(',')[1].strip() for line in status.splitlines() if line.rstrip().endswith('installed')}
    for kver in dict.fromkeys([os.uname().release, kernels()[-1]]):
        check(kver in built, f'{package} built for kernel {kver}', f'sudo dkms install --force {package} -k {kver}', 'not built')


DKMS_SOURCES = dict(DKMS, **{'cros-ec-usb/' + next(
    l.split('"')[1] for l in (A / 'cros-ec-usb/dkms.conf').read_text().splitlines() if l.startswith('PACKAGE_VERSION=')): A / 'cros-ec-usb'})
FINGERPRINT_DKMS = next(p for p in DKMS_SOURCES if p.startswith('cros-ec-usb/'))


def section(title):
    print(f'\n== {title}')


def base():
    section('Boot and kernel updates (install_fedora_ruby.py)')
    check(read('/sys/class/dmi/id/product_name') == 'Ruby', 'board is Ruby', problem=read('/sys/class/dmi/id/product_name'))
    if IS_ROOT:
        check(INSTALL.is_file(), f'{INSTALL} (install record)', problem='missing: not installed by this project?')
        check(KEY.is_file(), f'{KEY} (boot signing key)', problem='missing: kernel updates cannot be signed')
    else:
        say('skip', f'{INSTALL.parent} (install record, boot signing key): needs sudo')
    hook = read(HOOK)
    check(hook is not None and hook == HOOK_TEXT.replace(str(ROOT), str(KIT)).strip() and os.access(HOOK, os.X_OK),
          f'{HOOK} (kernel-update hook)', UPDATE, 'missing' if hook is None else 'differs from this checkout')
    # Fedora's kernel-install plugins run before the hook, and one failure ends the run.
    inspect = out(['kernel-install', 'inspect'])
    layout = next((l.split(':', 1)[1].strip() for l in inspect.splitlines() if l.strip().startswith('Layout:')), 'unknown')
    check(layout == 'bls', 'kernel-install uses the boot loader specification layout', UPDATE,
          f"layout is '{layout}': the rescue-image plugin fails and the hook is never reached")
    check(Path(LOADER_ENTRIES).is_dir(), f'{LOADER_ENTRIES} exists', UPDATE, 'missing: the rescue-image plugin fails without it')
    plugins = [l.split()[-1] for l in inspect.splitlines() if l.strip().endswith('.install')]
    check(plugins[-1:] == [str(HOOK)], 'the hook is the last kernel-install plugin', UPDATE, 'not listed')
    masked = sorted(p.name for p in HOOK.parent.iterdir() if p.is_symlink() and os.readlink(p) == '/dev/null')
    check(not masked, 'no kernel-install plugin is masked', 'sudo rm ' + ' '.join(str(HOOK.parent / m) for m in masked),
          ', '.join(masked))
    old = old_rescue_images()
    check(not old, 'no rescue image left from the old /boot layout', UPDATE, ', '.join(p.name for p in old), kind='warn')
    check((KIT / 'build/load_android_test').is_file(), f'{KIT}/build/load_android_test (boot-image validator)', UPDATE, 'missing')
    if ROOT.resolve() != KIT.resolve():
        stale = [n for n in KIT_CONTENT if not (same_tree(ROOT / n, KIT / n) if (ROOT / n).is_dir() else
                                                (KIT / n).is_file() and filecmp.cmp(ROOT / n, KIT / n, shallow=False))]
        check(not stale, f'{KIT} matches this checkout', UPDATE, 'out of date: ' + ', '.join(stale), kind='warn')
    files(BOOT, UPDATE)
    check(Path('/etc/kernel/cmdline').is_file(), '/etc/kernel/cmdline', problem='missing')
    check('modprobe.blacklist=xe' in (read('/proc/cmdline') or ''), 'booted with the Ruby command line',
          problem='modprobe.blacklist=xe not on the running command line')

    running, newest = os.uname().release, kernels()[-1]
    retry = f'sudo python3 {KIT}/tools/kernel_update_fedora.py update   (then reboot)'
    state = read(STATE / 'state.json')
    slot = json.loads(state).get('slot_kernel') if state else None
    if running == newest:
        say('ok', f'running the newest installed kernel ({running})')
    elif slot == newest:
        say('warn', f'kernel {newest} is in the boot partitions; {running} is still running', 'reboot')
    elif slot is None and not IS_ROOT:
        say('warn', f'running {running}; {newest} is installed. Whether it is in the boot partitions needs sudo to read',
            f'sudo python3 {KIT}/tools/kernel_update_fedora.py status   (reboot if slot A shows {newest})')
    else:
        say('FAIL', f'running {running}, but {newest} is installed and was not written to the boot partitions '
                    f"(slot A holds {slot or 'the running kernel'})", retry)

def drivers():
    section('Drivers and graphics (install_fedora_ruby.py)')
    for package in DKMS:
        dkms(package, UPDATE)
    loaded('coreboot_table', 'framebuffer_coreboot', 'vpd_sysfs', 'cros_ec_ishtp', 'xe')
    files(BASE, UPDATE)
    for path in ('/etc/modprobe.d/ruby-xe.conf', '/etc/modules-load.d/ruby-coreboot.conf'):
        check(Path(path).is_file(), path, problem='missing')
    unit('ruby-gpu.service')
    check(any(Path('/sys/class/drm').glob('card*-eDP-*')), 'internal panel driven by Xe', problem='no eDP connector')


def audio():
    section('Audio (install_ruby_audio.sh)')
    fix = 'sudo sh tools/install_ruby_audio.sh'
    for f in AUDIO_FW:
        check((FW / f).is_file() and (FW / f).stat().st_size > 0, f'firmware {FW / f}', fix, 'missing')
    files(AUDIO, UPDATE)
    unit('ruby-speaker-calibration.service')
    saved = Path('/') / CALIBRATION
    check(saved.is_dir() and any(saved.iterdir()), f'{saved} (saved factory calibration)', kind='warn',
          problem='missing; the service then relies on coreboot VPD alone')
    loaded('snd_sof_pci_intel_ptl', fix='sudo systemctl restart ruby-gpu.service, or reboot')
    check(read('/sys/module/snd_sof_pci/parameters/fw_path') == 'intel/sof-ipc4/ptl/ruby',
          'SOF uses the factory Ruby firmware (Dolby DAX)', 'reboot', read('/sys/module/snd_sof_pci/parameters/fw_path') or 'not set')
    cards = read('/proc/asound/cards') or ''
    check('sof-rt5682' in cards, 'sound card sof-rt5682 present', 'reboot; then journalctl -k -b | grep -i sof', 'not found')
    controls = out(['amixer', '-c', 'sofrt5682', 'controls'], user=True)
    if controls:
        check('DAX' in controls, 'Dolby DAX mixer controls present', fix, 'none: stock SOF topology is loaded')
    sinks = out(['wpctl', 'status'], user=True)
    if sinks:
        check('Speaker' in sinks or 'sof-rt5682' in sinks, 'PipeWire sees the sound card', kind='warn',
              problem='not listed by wpctl status')


def sensors():
    section('Light sensor (install_ruby_sensors.sh)')
    fix = 'sudo sh tools/install_ruby_sensors.sh'
    check((FW / SENSOR_FW).is_file() and (FW / SENSOR_FW).stat().st_size > 0, f'firmware {FW / SENSOR_FW}', fix, 'missing')
    files(SENSORS, fix)
    check('acpi_als' not in modules(), 'acpi_als (always reads 0) not loaded', 'reboot', 'loaded')
    light = [p.parent for p in Path('/sys/bus/iio/devices').glob('*/name') if read(p) == 'cros-ec-light']
    if check(light, 'cros-ec-light sensor present', 'reboot; then journalctl -k -b | grep -i ish', 'not found'):
        lux = read(light[0] / 'in_illuminance_input')
        check(lux is not None, f'light sensor reads ({lux} lux)', problem='in_illuminance_input unreadable')


def fingerprint():
    section('Fingerprint reader (install_fingerprint_fedora.sh, optional)')
    fix = 'sudo sh tools/install_fingerprint_fedora.sh'
    release = out(['rpm', '-q', '--qf', '%{RELEASE}', 'libfprint'])
    if not list(Path('/usr/src').glob('cros-ec-usb-*')) and 'crfpmoc' not in release:
        return say('--', f'not installed ({fix})')
    dkms(FINGERPRINT_DKMS, UPDATE)
    check(not Path('/etc/modprobe.d/ruby-fingerprint.conf').exists(), 'cros_ec_usb loads at boot', fix,
          '/etc/modprobe.d/ruby-fingerprint.conf still blacklists it')
    loaded('cros_ec_usb', fix='sudo modprobe cros_ec_usb')
    check(Path('/dev/cros_fp').exists(), '/dev/cros_fp', 'sudo modprobe -a cros_ec_usb cros_ec_dev cros_ec_chardev', 'missing')
    spec = (ROOT / 'assets/packages/libfprint-crfpmoc/libfprint.spec').read_text()
    wanted = next(l.split()[1] for l in spec.splitlines() if l.startswith('Release:')).replace('%{?dist}', '')
    check(release.startswith(wanted), f'libfprint is this project\'s build ({wanted})', fix, release or 'not installed')
    check(out(['rpm', '-q', 'fprintd']).startswith('fprintd-'), 'fprintd installed', fix, 'not installed')
    conf = read('/etc/dnf/dnf.conf') or ''
    check(any(l.startswith('excludepkgs=') and 'libfprint' in l for l in conf.splitlines()),
          'dnf holds libfprint back (excludepkgs)', fix, 'missing: a Fedora update would replace the patched library')
    check('with-fingerprint' in out(['authselect', 'current']), 'fingerprint enabled for sudo and login (authselect)',
          'sudo authselect enable-feature with-fingerprint', 'not enabled', kind='warn')
    if USER and USER != 'root':
        prints = out(['fprintd-list', USER])
        check(' - #' in prints, f'fingerprints enrolled for {USER}', 'fprintd-enroll', 'none', kind='warn')


def optional(title, entries, installer, body):
    section(f'{title} ({installer}, optional)')
    fix = f'sudo sh tools/{installer}'
    if not Path(entries[0][1]).exists():
        return say('--', f'not installed ({fix})')
    files(entries, fix)
    body(fix)


def glowbar(fix):
    led = Path('/sys/class/chromeos/cros_ec/lightbar/led_rgb')
    if check(led.exists(), 'EC lightbar present', problem='cros_ec_lightbar not loaded'):
        st = led.stat()
        check(grp.getgrgid(st.st_gid).gr_name == 'video' and st.st_mode & 0o020, 'lightbar writable by the video group',
              'sudo udevadm trigger --action=add /sys/bus/platform/devices/cros-ec-lightbar.*', 'udev rule not applied')
    if USER and USER != 'root':
        check(USER in grp.getgrnam('video').gr_mem, f'{USER} is in the video group', f'sudo usermod -aG video {USER}; reboot', 'no')
    unit('ruby-glowbar.service', user=True, fix='systemctl --user daemon-reload && systemctl --user enable --now ruby-glowbar')


def power(fix):
    unit('ruby-power-mode.service', active=False, fix=fix)


def charge_limit():
    section('Charge limit (90-ruby-charge-limit.rules, optional)')
    fix = f'sudo install -Dm644 {CHARGE[0].relative_to(ROOT)} /etc/udev/rules.d/'
    if not Path(CHARGE[1]).exists():
        return say('--', f'not installed ({fix})')
    files([CHARGE], fix)
    bat = Path('/sys/class/power_supply/BAT0')
    got = (read(bat / 'charge_control_start_threshold'), read(bat / 'charge_control_end_threshold'))
    check(got == ('75', '80'), 'battery thresholds are 75-80%', 'sudo udevadm trigger --action=add /sys/class/power_supply/BAT0',
          f'{got[0]}-{got[1]}')


def system():
    section('System')
    for user in (False, True):
        if user and not USER:
            continue
        failed = out(['systemctl'] + (['--user'] if user else []) + ['--failed', '--no-legend', '--plain'], user)
        names = [l.split()[0] for l in failed.splitlines() if l.split()]
        kind = 'user' if user else 'system'
        say('warn', f"failed {kind} units: {', '.join(names)}") if names else say('ok', f'no failed {kind} units')
    mode = out(['getenforce']) or 'unknown'
    say('ok', 'SELinux enforcing') if mode == 'Enforcing' else say('warn', f'SELinux is {mode.lower()}', 'docs/maintenance.md, SELinux')


def main():
    base()
    drivers()
    audio()
    sensors()
    fingerprint()
    optional('Glowbar', GLOWBAR, 'install_glowbar.sh', glowbar)
    optional('Automatic brightness', AUTOBRIGHTNESS, 'install_autobrightness.sh', lambda fix: unit(
        'ruby-autobrightness.service', user=True,
        fix='systemctl --user daemon-reload && systemctl --user enable --now ruby-autobrightness'))
    optional('Power mode', POWER, 'install_power_mode.sh', power)
    charge_limit()
    system()
    print(f"\n{counts['ok']} ok, {counts['FAIL']} failed, {counts['warn']} warnings."
          + ('' if IS_ROOT else ' Run with sudo to include the root-only checks.'))
    sys.exit(1 if counts['FAIL'] else 0)


if __name__ == '__main__':
    main()
