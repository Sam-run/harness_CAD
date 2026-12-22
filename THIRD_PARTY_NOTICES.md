# 第三方声明

`client.js` 是浏览器端结果页的打包产物（源码在 `client-src/`，用 `npm run build:client` 生成），其中包含下面这个库的代码。压缩打包时版权声明会被去掉，所以在这里保留。

## three.js 0.187.0

用途：结果页里的三维查看器（`client-src/viewer.js`），包括 STLLoader、OrbitControls、RoomEnvironment、BufferGeometryUtils。
许可证：MIT。https://github.com/mrdoob/three.js

```
The MIT License

Copyright © 2010-2026 three.js authors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in
all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN
THE SOFTWARE.
```

## FreeCAD

本插件不包含 FreeCAD 的代码，只调用用户自己安装的 `freecadcmd`，在它自带的 Python 里运行 `runtime/freecad/` 下的脚本。FreeCAD 使用 LGPL-2.1-or-later，由用户自行安装。
