# Multi-stage CI base images for AUR-packages workflows.
#
# Targets:
#   - builder: pure updated archlinux:base-devel for clean package builds
#              (no extra tools like git/paru/namcap that could mask makedepends)
#   - tools:   adds nvchecker, devtools, and git for fast daily version checks

FROM archlinux:base-devel AS builder

# Enable parallel downloads, multilib, and disable debug packages globally.
RUN sed -i 's/^#\?ParallelDownloads.*/ParallelDownloads = 10/' /etc/pacman.conf \
 && grep -q '^ParallelDownloads' /etc/pacman.conf \
    || sed -i '/^\[options\]/a ParallelDownloads = 10' /etc/pacman.conf \
 && printf '\n[multilib]\nInclude = /etc/pacman.d/mirrorlist\n' >> /etc/pacman.conf \
 && pacman -Syu --noconfirm \
 && pacman -Scc --noconfirm \
 && mkdir -p /etc/makepkg.conf.d \
 && printf "OPTIONS+=('!debug')\n" > /etc/makepkg.conf.d/no-debug.conf \
 && useradd -m builder \
 && printf 'builder ALL=(ALL) NOPASSWD: ALL\n' > /etc/sudoers.d/builder \
 && chmod 0440 /etc/sudoers.d/builder

FROM builder AS tools

RUN pacman -S --noconfirm --needed nvchecker devtools git \
 && pacman -Scc --noconfirm
