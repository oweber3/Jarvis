import { FRAG_SRC, VERT_SRC } from "@/generated/orbPalette"
import { margin, type Colours, type Frame } from "@/phone/orbModel"
import { renderSoftware } from "@/phone/orbSoftware"

type Draw = (frame: Frame, size: number, colours: Colours) => void

function webGL(canvas: HTMLCanvasElement) {
  const gl = canvas.getContext("webgl2", { alpha: true, premultipliedAlpha: false, antialias: true })
  if (!gl) return null
  const program = gl.createProgram()
  if (!program) return null
  for (const [stage, source] of [[gl.VERTEX_SHADER, VERT_SRC], [gl.FRAGMENT_SHADER, FRAG_SRC]] as const) {
    const shader = gl.createShader(stage)
    if (!shader) {
      gl.deleteProgram(program)
      return null
    }
    gl.shaderSource(shader, source)
    gl.compileShader(shader)
    gl.attachShader(program, shader)
    gl.deleteShader(shader)
  }
  gl.linkProgram(program)
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
    gl.deleteProgram(program)
    return null
  }
  gl.useProgram(program)
  gl.enable(gl.BLEND)
  gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA)
  gl.clearColor(0, 0, 0, 0)
  const uniforms = new Map<string, WebGLUniformLocation | null>()
  function uniform(name: string) {
    if (!uniforms.has(name)) uniforms.set(name, gl!.getUniformLocation(program!, "u_" + name))
    return uniforms.get(name)!
  }
  const draw: Draw = (frame, size, colours) => {
    if (canvas.width !== size || canvas.height !== size) canvas.width = canvas.height = size
    const pad = margin(size)
    gl.viewport(-pad, -pad, size + 2 * pad, size + 2 * pad)
    gl.clear(gl.COLOR_BUFFER_BIT)
    for (const [key, value] of Object.entries(frame)) gl.uniform1f(uniform(key), value)
    colours.forEach(([r, g, b], i) => gl.uniform3f(uniform("color" + i), r, g, b))
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4)
  }
  return { draw, dispose: () => gl.deleteProgram(program) }
}

export function createOrb(host: HTMLElement) {
  function mount() {
    const canvas = document.createElement("canvas")
    canvas.style.width = "100%"
    canvas.style.display = "block"
    host.replaceChildren(canvas)
    return canvas
  }
  const canvas = mount()
  let gpu = webGL(canvas)
  let software: CanvasRenderingContext2D | null = null
  let image: ImageData
  let previous: Parameters<Draw> | undefined
  const draw: Draw = (frame, size, colours) => {
    previous = [frame, size, colours]
    if (gpu) return gpu.draw(frame, size, colours)
    software ??= mount().getContext("2d")
    if (!software) return
    const n = Math.min(64, size)
    if (image?.width !== n) {
      software.canvas.width = software.canvas.height = n
      image = software.createImageData(n, n)
    }
    renderSoftware(frame, n, colours, image.data)
    software.putImageData(image, 0, 0)
  }
  function lost() {
    gpu = null
    if (previous) draw(...previous)
  }
  canvas.addEventListener("webglcontextlost", lost)
  return {
    draw,
    dispose() {
      canvas.removeEventListener("webglcontextlost", lost)
      gpu?.dispose()
      host.replaceChildren()
    },
  }
}
