# FreeCAD 1.1 执行镜像，给腾讯云 AGS 自定义沙箱工具使用（P0 验证）。
# 构建必须指定 linux/amd64。
#
# 用 AppImage 而不是 apt：Ubuntu 22.04 的 apt 源里 freecad 只有 0.19.2。
# 构建时用 --appimage-extract 解包，运行时不需要 FUSE。

FROM ubuntu:22.04

ARG FREECAD_VERSION=1.1.4
# AppImage 需先放到构建上下文：构建机无法直接访问 GitHub release，见 README。
ARG APPIMAGE=FreeCAD_1.1.4-Linux-x86_64-py311.AppImage

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    QT_QPA_PLATFORM=offscreen

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl \
      libgl1 libegl1 libglib2.0-0 libxrender1 libxext6 libsm6 libice6 \
      libxkbcommon0 libxkbcommon-x11-0 libdbus-1-3 libfontconfig1 \
 && rm -rf /var/lib/apt/lists/*

COPY ${APPIMAGE} /tmp/freecad.AppImage
RUN chmod +x /tmp/freecad.AppImage \
 && cd /tmp && ./freecad.AppImage --appimage-extract >/dev/null \
 && mv /tmp/squashfs-root /opt/freecad \
 && rm -f /tmp/freecad.AppImage

# AppRun 会设置库路径，freecadcmd 需要通过它启动。
# AppRun 的第一个参数是要运行的程序。包装脚本必须传入 freecadcmd 这个名字，
# 否则 AppRun 会把 /opt/... 路径当成文件打开，报 "File format not supported"。
RUN printf '%s\n' '#!/bin/sh' 'exec /opt/freecad/AppRun freecadcmd "$@"' > /usr/local/bin/freecadcmd \
 && chmod +x /usr/local/bin/freecadcmd

ENV AICAD_FREECADCMD=/usr/local/bin/freecadcmd

# 构建时验证：版本号必须是 1.1，否则构建失败。
RUN freecadcmd -c "import FreeCAD; v=FreeCAD.Version(); print('FREECAD_VERSION', v[0]+'.'+v[1]+'.'+v[2]); assert v[0]=='1' and v[1]=='1', v" \
 && echo "freecad ok"

WORKDIR /workspace
CMD ["freecadcmd", "-c", "import FreeCAD; print('FreeCAD', FreeCAD.Version()[0:3])"]
