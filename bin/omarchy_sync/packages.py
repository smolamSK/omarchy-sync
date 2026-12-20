"""Extra packages: what you installed beyond Omarchy's defaults, and whether this computer can have them."""

import re

from . import common
from .model import Action

SECTION = "packages"

# Never carried: the kernel, boot chain, keyrings, firmware and Omarchy itself belong to
# the machine and its architecture, and the installer already chose them.
DENY = re.compile(
    r"^(base|base-devel|linux(-.*)?|.*-keyring|.*firmware.*|limine.*|mkinitcpio.*|snapper|snap-pac|"
    r"grub|efibootmgr|systemd-boot.*|plymouth.*|omarchy(-.*)?|try-omarchy.*|archlinuxarm-.*|"
    r"asahi-.*|uboot-.*|raspberrypi-.*|nvidia.*|xf86-video-.*|vulkan-(intel|radeon|nouveau|asahi)|"
    r"intel-ucode|amd-ucode|.*-dkms|ex-vi-compat)$"
)


def _names(text: str) -> set:
    return {line.split()[0] for line in text.splitlines() if line.strip()}


def defaults(platform: str) -> set:
    names = _names(common.out(["omarchy-pkg-defaults", platform]))
    other = common.OMARCHY_PATH / "install/omarchy-other.packages"
    try:
        names |= {re.sub(r"\s*#.*$", "", l).strip() for l in other.read_text().splitlines()} - {""}
    except OSError:
        pass
    return names


def extras() -> dict:
    """Explicitly installed packages that are not Omarchy's defaults, split into repo and AUR."""
    explicit = _names(common.out(["pacman", "-Qqe"]))
    foreign = _names(common.out(["pacman", "-Qqm"]))
    base = defaults(common.platform())
    picked = sorted(p for p in explicit - base if not DENY.match(p))
    return {"repo": [p for p in picked if p not in foreign], "aur": [p for p in picked if p in foreign]}


def collect(ctx) -> None:
    found = extras()
    chosen = ctx.options.get("packages")
    if chosen is not None:
        found = {k: [p for p in v if p in chosen] for k, v in found.items()}
    common.write_json(ctx.stage / SECTION / "packages.json", found)
    ctx.report.ok(SECTION, f"{len(found['repo'])} from the repositories, {len(found['aur'])} from the AUR")


def _aur_known(names) -> set:
    if not names or not common.have("yay"):
        return set()
    r = common.run(["yay", "-Si", "--aur", "--", *names])
    return set(re.findall(r"^Name\s*:\s*(\S+)", r.stdout or "", re.M))


def _conflicts(command: list) -> dict:
    """{name: names it conflicts with} from `pacman -Si` / `yay -Si --aur` output."""
    r = common.run(command)
    out, name = {}, None
    for line in (r.stdout or "").splitlines():
        key, _, value = line.partition(":")
        key = key.strip()
        if key == "Name":
            name = value.strip()
        elif key == "Conflicts With" and name and value.strip() != "None":
            out[name] = {re.split(r"[<>=]", c)[0] for c in value.split()}
    return out


def _covered(repo_names, aur_names, installed) -> dict:
    """{package: installed package it conflicts with}: a stand-in for it is already here
    (libfprint for libfprint-git, the repo's dotnet-runtime for dotnet-runtime-bin...)."""
    found = {}
    if repo_names:
        found.update(_conflicts(["pacman", "-Si", "--", *repo_names]))
    if aur_names and common.have("yay"):
        found.update(_conflicts(["yay", "-Si", "--aur", "--", *aur_names]))
    out = {p: sorted(c & installed)[0] for p, c in found.items() if c & installed}
    # And the other way round: an installed package that declares the conflict itself
    # (noto-fonts-cjk-vf conflicts with noto-fonts-cjk).
    wanted = set(repo_names) | set(aur_names)
    for here, c in _conflicts(["pacman", "-Qi"]).items():
        for p in sorted(c & wanted):
            out.setdefault(p, here)
    return out


def plan(ctx) -> list:
    data = common.read_json(ctx.stage / SECTION / "packages.json", {})
    wanted = sorted(set(data.get("repo", [])) | set(data.get("aur", [])))
    if not wanted:
        return []
    installed = _names(common.out(["pacman", "-Qq"]))
    repo = _names(common.out(["pacman", "-Slq"]))
    missing = [p for p in wanted if p not in installed]
    aur = _aur_known([p for p in missing if p not in repo])
    arch = ctx.here.get("arch", "")
    actions = [Action(SECTION, "same", p) for p in wanted if p in installed]
    from_repo = [p for p in missing if p in repo]
    from_aur = [p for p in missing if p not in repo and p in aur]
    unavailable = [p for p in missing if p not in repo and p not in aur]
    covered = _covered(from_repo, from_aur, installed)
    for p, other in sorted(covered.items()):
        actions.append(Action(SECTION, "skipped", f"{p}: {other} is installed here and takes its place"))
    from_repo = [p for p in from_repo if p not in covered]
    from_aur = [p for p in from_aur if p not in covered]
    # One transaction per source, so root is asked for once each (not once per package).
    if from_repo:
        actions.append(Action(SECTION, "new", f"install {len(from_repo)}: {' '.join(from_repo)}",
                              lambda: _install(ctx, "omarchy-pkg-add", from_repo), root=True))
    if from_aur:
        actions.append(Action(SECTION, "new", f"install {len(from_aur)} from the AUR (builds here): {' '.join(from_aur)}",
                              lambda: _install(ctx, "omarchy-pkg-aur-add", from_aur), root=True))
    for p in unavailable:
        actions.append(Action(SECTION, "skipped", f"{p}: not available for {arch}{_near(p, repo)}"))
    return actions


def _near(name: str, repo: set) -> str:
    stem = re.sub(r"[-_](bin|git|stable|beta|nightly|appimage)$", "", name)
    near = sorted(p for p in repo if p != name and (p == stem or p.startswith(stem + "-")))[:3]
    return f" (similar here: {', '.join(near)})" if near else ""


def _argv(command: str, names) -> list:
    """The install command. Without a terminal (the GUI) sudo can't ask for the password,
    so pacman runs through pkexec and Omarchy's polkit agent asks instead."""
    if not common.gui():
        return [command, *names]
    if command == "omarchy-pkg-add":
        return ["pkexec", "pacman", "-S", "--needed", "--noconfirm", "--", *names]
    return ["yay", "-S", "--needed", "--noconfirm", "--sudo", "pkexec", "--", *names]


def _installed(names) -> bool:
    return common.run(["pacman", "-Q", "--", *names]).returncode == 0


def _install(ctx, command: str, names) -> None:
    common.say(f"\n→ {command} {' '.join(names)}")
    if common.run(_argv(command, names), capture=False).returncode == 0 and _installed(names):
        return
    if len(names) > 1:
        # One bad package fails the whole transaction; find out which, install the rest.
        # Each goes through the single-package path, so a failed AUR build still names its -bin.
        for p in names:
            if _installed([p]):
                continue
            try:
                _install(ctx, command, [p])
            except RuntimeError:
                ctx.report.fail(SECTION, f"{p} did not install")
        return
    if command == "omarchy-pkg-aur-add" and not names[0].endswith("-bin"):
        # A source build can break here (a newer library, a missing toolchain) while
        # the prebuilt package works: aura's Rust build rejects OpenSSL 4, aura-bin runs.
        # But a -bin package is a different package, maybe from another maintainer or
        # upstream, and it was not in the plan you confirmed: name it, never install it.
        hint = _prebuilt_hint(names[0])
        if hint:
            ctx.report.note(SECTION, hint)
    raise RuntimeError(f"{names[0]} did not install")


def _prebuilt_hint(name: str) -> str:
    """Who publishes <name>-bin and from where, so you can judge it before installing it yourself."""
    prebuilt = f"{name}-bin"
    if not common.have("yay"):
        return ""
    r = common.run(["yay", "-Si", "--aur", "--", prebuilt])
    info = {}
    for line in (r.stdout or "").splitlines():
        key, _, value = line.partition(":")
        info.setdefault(key.strip(), value.strip())
    if info.get("Name") != prebuilt:
        return ""
    who = info.get("Maintainer") or "no maintainer"
    return (f"{name} did not build here. The AUR has a separate prebuilt package, {prebuilt} "
            f"{info.get('Version', '')} (maintainer: {who}, upstream: {info.get('URL') or 'unknown'}); "
            f"it was not installed. If you trust it: yay -S {prebuilt}")
