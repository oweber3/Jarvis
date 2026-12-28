"""Render the voice orb into an ordinary alpha image, independent of the window surface."""
from __future__ import annotations

from dataclasses import fields

from PyQt6.QtGui import QGuiApplication, QImage, QOffscreenSurface, QOpenGLContext, QSurfaceFormat, QVector3D

from desktop_app.orb_light import Frame, PALETTES, render, viewport_margin
from desktop_app.orb_shader import FRAG_SRC, VERT_SRC
from jarvis.debug import debug_log


class _OffscreenGL:
    """A private core context, one reusable framebuffer and no visible GL surface."""

    def __init__(self):
        from PyQt6.QtOpenGL import (
            QOpenGLFunctions_4_1_Core, QOpenGLShader, QOpenGLShaderProgram, QOpenGLVertexArrayObject,
        )

        fmt = QSurfaceFormat()
        fmt.setVersion(4, 1)
        fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
        self.context = QOpenGLContext()
        self.context.setFormat(fmt)
        if not self.context.create() or self.context.format().version() < (4, 1):
            raise RuntimeError("OpenGL 4.1 unavailable")
        self.surface = QOffscreenSurface()
        self.surface.setFormat(self.context.format())
        self.surface.create()
        if not self.context.makeCurrent(self.surface):
            raise RuntimeError("No offscreen surface")
        try:
            self.gl = QOpenGLFunctions_4_1_Core()
            if not self.gl.initializeOpenGLFunctions():
                raise RuntimeError("OpenGL functions unavailable")
            self.program = QOpenGLShaderProgram()
            for stage, source in ((QOpenGLShader.ShaderTypeBit.Vertex, VERT_SRC),
                                  (QOpenGLShader.ShaderTypeBit.Fragment, FRAG_SRC)):
                core = source.replace("#version 300 es", "#version 410 core").replace("precision highp float;", "")
                if not self.program.addShaderFromSourceCode(stage, core):
                    raise RuntimeError("Orb shader unavailable")
            self.vao = QOpenGLVertexArrayObject()
            if not self.program.link() or not self.vao.create():
                raise RuntimeError("Orb program unavailable")
            self.vao.bind()
            self.gl.glEnable(0x0BE2)  # GL_BLEND
            self.gl.glBlendFunc(0x0302, 0x0303)  # SRC_ALPHA, ONE_MINUS_SRC_ALPHA
            self.gl.glClearColor(0, 0, 0, 0)
            self.buffer = None
        finally:
            self.context.doneCurrent()

    def draw(self, frame: Frame, size: int, colour: str) -> QImage:
        from PyQt6.QtOpenGL import QOpenGLFramebufferObject

        if not self.context.makeCurrent(self.surface):
            raise RuntimeError("Lost orb context")
        try:
            if self.buffer is None or self.buffer.width() != size:
                self.buffer = QOpenGLFramebufferObject(size, size)
            if not self.buffer.bind() or not self.program.bind():
                raise RuntimeError("Lost orb framebuffer")
            margin = viewport_margin(size)
            side = size + 2 * margin
            self.gl.glViewport(-margin, -margin, side, side)
            self.gl.glClear(0x4000)  # GL_COLOR_BUFFER_BIT
            for field in fields(frame):
                self.program.setUniformValue("u_" + field.name, float(getattr(frame, field.name)))
            for i, rgb in enumerate(PALETTES[colour]):
                self.program.setUniformValue(f"u_color{i}", QVector3D(*rgb))
            self.gl.glDrawArrays(5, 0, 4)  # GL_TRIANGLE_STRIP
            image = self.buffer.toImage()
            # Qt assumes premultiplication. WebGL presents the blended result as straight RGBA.
            if image.format() == QImage.Format.Format_ARGB32_Premultiplied:
                image.reinterpretAsFormat(QImage.Format.Format_ARGB32)
            elif image.format() == QImage.Format.Format_RGBA8888_Premultiplied:
                image.reinterpretAsFormat(QImage.Format.Format_RGBA8888)
            if image.isNull() or image.pixelColor(0, 0).alpha() or not image.pixelColor(size//2, size//2).alpha():
                raise RuntimeError("Invalid orb image")
            return image
        finally:
            self.context.doneCurrent()

    def close(self):
        if self.context.makeCurrent(self.surface):
            self.vao.destroy()
            self.buffer = self.program = None
            self.context.doneCurrent()
        self.surface.destroy()


class Renderer:
    """Try the GPU once. Missing, unusable or lost contexts fall back on the same frame."""

    def __init__(self):
        self._gpu = None
        self._software = QGuiApplication.platformName() in ("offscreen", "minimal")

    def draw(self, frame: Frame, size: int, colour: str) -> QImage:
        if not self._software or self._gpu is not None:
            try:
                if self._gpu is None:
                    self._gpu = _OffscreenGL()
                return self._gpu.draw(frame, size, colour)
            except (ImportError, RuntimeError, AttributeError, OSError):
                debug_log("orb using software rendering", "desktop")
                self._software = True
                self.close()
        size = min(size, 64)
        pixels = render(frame, size, colour)
        return QImage(pixels.data, size, size, 4 * size, QImage.Format.Format_RGBA8888).copy()

    def close(self):
        if self._gpu is not None:
            gpu, self._gpu = self._gpu, None
            try:
                gpu.close()
            except RuntimeError:
                # The platform can destroy the context before notifying the widget.
                debug_log("orb context already released", "desktop")
