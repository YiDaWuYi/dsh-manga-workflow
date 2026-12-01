/**
 * Host half of the manga workbench: serves /manga-desk/* routes used by the
 * sidebar panel and runs the local workflow scripts on request.
 */
import { existsSync, readFileSync, writeFileSync, appendFileSync, readdirSync, mkdirSync, statSync, lstatSync, unlinkSync, copyFileSync, rmSync } from 'node:fs'
import { spawn, spawnSync, execFileSync, execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { ensureProject, findProject, ensureDoneDir, listProjects, touchProject, projectsRoot, doneRoot } from './project.js'
import path from 'node:path'
import os from 'node:os'
import { fileURLToPath } from 'node:url'
import { createServer } from 'node:http'
import { randomBytes } from 'node:crypto'
import { deflateSync } from 'node:zlib'
import dns from 'node:dns'

// Node 18+ 默认优先 IPv6;本机到 GitHub 的 IPv6 常被掐断,表现为 fetch failed(cause 里才是真原因)
try { dns.setDefaultResultOrder('ipv4first') } catch (e) { /* 老 Node 没有这个 API,忽略 */ }

const EXTS = ['.webp', '.png', '.jpg', '.jpeg', '.bmp']

function json(res, status, body) {
  res.statusCode = status
  res.setHeader('content-type', 'application/json; charset=utf-8')
  res.setHeader('cache-control', 'no-store')
  res.end(JSON.stringify(body))
}

function loadJson(file) {
  if (!existsSync(file)) return {}
  try {
    return JSON.parse(readFileSync(file, 'utf8'))
  } catch {
    return {}
  }
}

function listPages(folder) {
  let files = []
  try {
    files = readdirSync(folder)
  } catch {
    return []
  }
  return files
    .filter((f) => EXTS.some((e) => f.toLowerCase().endsWith(e)))
    .sort()
    .map((f) => ({ page: f.replace(/\.[^.]+$/, ''), file: f }))
}

const jobChildren = new Map()   // jobId -> Set<ChildProcess>(模块级,取消任务时杀进程树)

function runProcess(pythonPath, args, env, onData, jobId) {
  return new Promise((resolve) => {
    let out = ''
    let err = ''
    let done = false
    const finish = (code) => {
      if (done) return
      done = true
      resolve({ code, out, err })
    }
    let child
    try {
      child = spawn(pythonPath, args, { env: { ...process.env, ...env }, windowsHide: true })
      if (jobId) {
        let st = jobChildren.get(jobId)
        if (!st) { st = new Set(); jobChildren.set(jobId, st) }
        st.add(child)
        child.on('close', () => { try { st.delete(child) } catch (e) { /* ignore */ } })
      }
    } catch (e) {
      finish(-1)
      err = String(e)
      return
    }
    const push = (d) => {
      const t = d.toString()
      out += t
      if (onData) { try { onData(t) } catch {} }
    }
    child.stdout?.on('data', push)
    child.stderr?.on('data', (d) => { err += d.toString() })
    child.on('error', (e) => { err += String(e); finish(-1) })
    child.on('close', (code) => finish(typeof code === 'number' ? code : -1))
  })
}

function readBody(req, limit = 8_000_000) {
  return new Promise((resolve, reject) => {
    const chunks = []
    let size = 0
    req.on('data', (c) => {
      size += c.length
      if (size > limit) {
        reject(new Error('请求体过大'))
        req.destroy()
        return
      }
      chunks.push(c)
    })
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')))
    req.on('error', reject)
  })
}

/** CRC32(用于 PNG chunk)。 */
function crc32(buf) {
  let crc = 0xffffffff
  for (let n = 0; n < buf.length; n++) {
    let c = (crc ^ buf[n]) & 0xff
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    crc = (crc >>> 8) ^ c
  }
  return (crc ^ 0xffffffff) >>> 0
}

function pngChunk(type, data) {
  const len = Buffer.alloc(4)
  len.writeUInt32BE(data.length, 0)
  const t = Buffer.from(type, 'ascii')
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(Buffer.concat([t, data])), 0)
  return Buffer.concat([len, t, data, crc])
}

/**
 * 生成一张"白底 + 绿色向上三角形"的 PNG,用于验证模型是否真能看图。
 * 不依赖任何图像库,纯 Buffer + zlib。
 */
function makeVisionTestPng(size = 128) {
  const w = size
  const h = size
  const stride = w * 3 + 1
  const raw = Buffer.alloc(stride * h)
  const topY = Math.round(h * 0.10)
  const botY = Math.round(h * 0.90)
  const cx = w / 2
  const maxHalf = w / 2 - Math.round(w * 0.10)
  for (let y = 0; y < h; y++) {
    const row = y * stride
    raw[row] = 0
    const t = (y - topY) / (botY - topY)
    const inside = y >= topY && y <= botY
    const half = inside ? t * maxHalf : -1
    for (let x = 0; x < w; x++) {
      const o = row + 1 + x * 3
      const isTriangle = inside && Math.abs(x - cx) <= half
      if (isTriangle) {
        raw[o] = 0
        raw[o + 1] = 170
        raw[o + 2] = 60
      } else {
        raw[o] = 255
        raw[o + 1] = 255
        raw[o + 2] = 255
      }
    }
  }
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(w, 0)
  ihdr.writeUInt32BE(h, 4)
  ihdr[8] = 8   // bit depth
  ihdr[9] = 2   // color type: truecolor RGB
  ihdr[10] = 0
  ihdr[11] = 0
  ihdr[12] = 0
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    pngChunk('IHDR', ihdr),
    pngChunk('IDAT', deflateSync(raw, { level: 9 })),
    pngChunk('IEND', Buffer.alloc(0)),
  ])
}

// ---------------- 运行环境探测(自带工具链 + Python) ----------------
const REQUIRED_SCRIPTS = ['ocr_regions.py', 'embed_regions.py', 'translate.py',
  'proofread.py', 'styles.py', 'styles.json']

const DEP_MODULES = [
  { pkg: 'PIL', tier: 'base', label: '图像处理(Pillow)' },
  { pkg: 'numpy', tier: 'base', label: 'numpy' },
  { pkg: 'cv2', tier: 'base', label: '图像匹配(OpenCV)' },
  { pkg: 'requests', tier: 'base', label: '下载模型(huggingface)' },
  { pkg: 'torch', tier: 'ocr', label: 'PyTorch(本地 OCR)' },
  { pkg: 'manga_ocr', tier: 'ocr', label: '日文 OCR(manga-ocr)' },
  { pkg: 'easyocr', tier: 'ocr', label: '韩英 OCR(easyocr)' },
  { pkg: 'iopaint', tier: 'gpu', label: 'GPU 去字(iopaint)' },
]

const _PY_CACHE = new Map()

// ---------------- 安装位置(必须非 C 盘) ----------------
function setupCfgFile(home) {
  return path.join(home || os.homedir(), '.manga-workflow', 'setup.json')
}

function readSetupCfg(home) {
  const f = setupCfgFile(home)
  const d = (() => { try { return JSON.parse(readFileSync(f, 'utf8')) } catch { return {} } })()
  return {
    envDir: typeof d.envDir === 'string' ? d.envDir : '',
    // 用户手动指定的 Python(留空=自动选);面板上的「用哪个 Python」就存这里
    pythonPath: typeof d.pythonPath === 'string' ? d.pythonPath : '',
  }
}

function writeSetupCfg(home, patch) {
  const cur = readSetupCfg(home)
  const next = { ...cur, ...(patch || {}) }
  const f = setupCfgFile(home)
  try {
    mkdirSync(path.dirname(f), { recursive: true })
    writeFileSync(f, JSON.stringify(next, null, 2), 'utf8')
  } catch (e) { /* 只读环境忽略 */ }
  return next
}

/** 校验安装目录:必须是绝对路径,且不能在 C 盘。 */
function validateEnvDir(dir) {
  const d = String(dir || '').trim()
  if (!d) return { valid: false, reason: '请先选择安装位置(不要装在 C 盘)' }
  if (!/^[A-Za-z]:[\\/]/.test(d) && !d.startsWith('\\\\')) {
    return { valid: false, reason: '请填写绝对路径,例如 D:\\dsh-manga-env' }
  }
  const drive = /^([A-Za-z]):/.exec(d)
  if (drive && drive[1].toUpperCase() === 'C') {
    return { valid: false, reason: '禁止安装在 C 盘,请换一个盘(如 D:\\dsh-manga-env)' }
  }
  return { valid: true, reason: '' }
}

/** 给用户推荐几个非 C 盘位置(取存在的第一个盘)。 */
function suggestEnvDirs() {
  const out = []
  for (const letter of ['D', 'E', 'F', 'G', 'H']) {
    const root = letter + ':\\'
    try {
      if (existsSync(root)) {
        out.push(path.join(letter + ':', 'dsh-manga-env'))
        out.push(path.join(letter + ':', 'manga-env'))
      }
    } catch (e) { /* 无此盘 */ }
  }
  return out.slice(0, 4)
}



function probePython(cmd) {
  try {
    const out = execFileSync(cmd, ['-c', 'import sys;print("%d.%d" % sys.version_info[:2])'],
      { encoding: 'utf8', timeout: 20000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] }).trim()
    const [maj, min] = out.split('.').map(Number)
    if (maj === 3 && min >= 9) return { path: cmd, version: out }
  } catch (e) { /* 不可用 */ }
  return null
}

// 异步版:起 python 约 70–150ms,同步版会把 DSH 主线程卡住(点按钮要等一秒就是这个)。
// 面板里的「探环境/查依赖/算成本」一律走异步,别再用 execFileSync。
const execFileAsync = promisify(execFile)
const PY_VERSION_CODE = 'import sys;print("%d.%d" % sys.version_info[:2])'

async function probePythonAsync(cmd, errs) {
  try {
    const { stdout } = await execFileAsync(cmd, ['-c', PY_VERSION_CODE],
      { encoding: 'utf8', timeout: 20000, windowsHide: true })
    const out = String(stdout || '').trim()
    const [maj, min] = out.split('.').map(Number)
    if (maj === 3 && min >= 9) return { path: cmd, version: out }
    if (errs) errs.push('版本不符: ' + (out || '(空输出)'))
  } catch (e) {
    if (errs) errs.push(String((e && (e.code || e.message)) || e))
  }
  return null
}

// 系统级发现:解决「装了 Python,但没勾 Add to PATH / 没装 py 启动器」导致检测不到的情况。
// 3.14+ 的 Python Install Manager 把运行时放在 %LOCALAPPDATA%\Python\pythoncore-3.15-64\,
// 这种路径既不在 PATH 里,老版本的 py 启动器也不会列出,所以要把注册表与常见目录都扫一遍。
let _DISCOVERED_PY = { at: 0, list: [] }
const DISCOVER_TTL_MS = 60 * 1000

function discoverInstalledPythons(force) {
  const now = Date.now()
  if (!force && _DISCOVERED_PY.list.length && now - _DISCOVERED_PY.at < DISCOVER_TTL_MS) {
    return _DISCOVERED_PY.list
  }
  const out = []
  const seen = new Set()
  const push = (p, source) => {
    let v = String(p || '').trim().replace(/^["']|["']$/g, '')
    if (!v || !/pythonw?\.exe$/i.test(v)) return
    if (!/^[A-Za-z]:[\\/]/.test(v)) return
    v = v.replace(/\//g, '\\')
    const k = v.toLowerCase()
    if (seen.has(k)) return
    seen.add(k)
    out.push({ path: v, source })
  }
  if (process.platform === 'win32') {
    // ① py 启动器:py -0p 会列出所有已登记版本,每行末尾就是完整路径
    try {
      const txt = execFileSync('py', ['-0p'],
        { encoding: 'utf8', timeout: 15000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] })
      for (const line of String(txt).split(/\r?\n/)) {
        const m = /([A-Za-z]:\\[^\r\n]*?pythonw?\.exe)\s*$/i.exec(line.trim())
        if (m) push(m[1], 'py 启动器')
      }
    } catch (e) { /* 没装 py 启动器 */ }
    // ② 注册表(PEP 514):python.org 安装器与部分 pymanager 安装都会写这里
    // reg 不在 PATH 时(DSH 进程的 PATH 可能被裁剪)改用 System32 下的绝对路径
    const sysRoot = process.env.SystemRoot || process.env.windir || 'C:\\Windows'
    const regExe = (() => {
      const abs = path.join(sysRoot, 'System32', 'reg.exe')
      return existsSync(abs) ? abs : 'reg'
    })()
    for (const root of ['HKCU\\Software\\Python\\PythonCore',
      'HKLM\\Software\\Python\\PythonCore',
      'HKLM\\Software\\WOW6432Node\\Python\\PythonCore']) {
      try {
        const txt = execFileSync(regExe, ['query', root, '/s', '/v', 'ExecutablePath'],
          { encoding: 'utf8', timeout: 15000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] })
        for (const line of String(txt).split(/\r?\n/)) {
          const m = /ExecutablePath\s+REG_\w+\s+(.+?)\s*$/i.exec(line)
          if (m) push(m[1], '注册表')
        }
      } catch (e) { /* 没有这个键 */ }
    }
    // ③ 常见安装目录(含 pythoncore-3.x-64 / Python313 这类布局)
    // 注意:DSH 进程里的环境变量不一定齐全,拿不到就用 %USERPROFILE% / %SystemRoot% 推。
    const home = (() => { try { return os.homedir() } catch (e) { return '' } })()
    const bases = [
      process.env.LOCALAPPDATA || (home ? path.join(home, 'AppData', 'Local') : ''),
      process.env.PROGRAMFILES || 'C:\\Program Files',
      process.env['PROGRAMFILES(X86)'] || 'C:\\Program Files (x86)',
    ]
    for (const base of bases) {
      if (!base) continue
      for (const sub of ['Programs\\Python', 'Python']) {
        const dir = path.join(base, sub)
        let names = []
        try { names = readdirSync(dir) } catch (e) { continue }
        for (const name of names) {
          if (!/^python(core-)?3/i.test(name)) continue
          const exe = path.join(dir, name, 'python.exe')
          if (existsSync(exe)) push(exe, '系统已安装')
        }
      }
      // pymanager 的入口目录(bin\python.exe 是个转发器)
      const shim = path.join(base, 'Python', 'bin', 'python.exe')
      if (existsSync(shim)) push(shim, '系统已安装')
    }
  }
  _DISCOVERED_PY = { at: now, list: out }
  return out
}

// 探测轨迹:写 ~/.manga-workflow/python_probe.log(只留尾部 200 条)。
// 用户不用开面板,也能直接读这个文件定位「为什么没选中新装的 3.15」。
const PROBE_LOG_FILE = path.join(os.homedir(), '.manga-workflow', 'python_probe.log')
function writeProbeLog(entry) {
  const targets = [PROBE_LOG_FILE, path.join(os.tmpdir(), 'manga-python-probe.log')]
  for (const file of targets) {
    try {
      mkdirSync(path.dirname(file), { recursive: true })
      let lines = []
      try { lines = readFileSync(file, 'utf8').split('\n').filter(Boolean) } catch (e) { lines = [] }
      lines.push(JSON.stringify(entry))
      if (lines.length > 200) lines = lines.slice(-200)
      writeFileSync(file, lines.join('\n') + '\n', 'utf8')
      return file
    } catch (e) { /* 这个位置写不了,换下一个 */ }
  }
  return ''
}

function pythonCandidates({ pythonPath, pluginDir, envDir: envDirArg, refresh }) {
  const out = []
  const add = (p, source) => {
    if (!p) return
    const k = String(p).toLowerCase()
    if (out.some((o) => String(o.path).toLowerCase() === k)) return
    out.push({ path: p, source })
  }
  const envDir = String(envDirArg || '').trim()
  // 用户手动指定的若是「基础解释器」(如 ...\Python315\python.exe),而安装位置里已经用
  // 它建出了 venv(依赖装在那里面),就自动改用那个 venv——否则会拿没装依赖的基础解释器
  // 去查依赖,面板永远显示缺包。
  let pin = pythonPath
  if (pin && envDir) {
    const venvPy = process.platform === 'win32'
      ? path.join(envDir, 'Scripts', 'python.exe')
      : path.join(envDir, 'bin', 'python')
    if (existsSync(venvPy)) {
      const base = readVenvBase(envDir)
      try {
        if (base && base.home &&
            path.resolve(base.home).toLowerCase() === path.dirname(path.resolve(pin)).toLowerCase()) {
          pin = venvPy
        }
      } catch (e) { /* 比较失败就不换 */ }
    }
  }
  add(pin, pin && pin !== pythonPath ? '安装位置(带依赖)' : '插件配置')
  add(process.env.DSH_MANGA_PYTHON, '环境变量 DSH_MANGA_PYTHON')
  if (envDir) {
    add(path.join(envDir, 'Scripts', 'python.exe'), '安装位置')
    add(path.join(envDir, 'bin', 'python'), '安装位置')
    // 用户直接把「安装目录」填进来时(如 ...\Python315)，python.exe 就在根上
    add(path.join(envDir, 'python.exe'), '安装位置')
  }
  if (pluginDir) {
    add(path.join(pluginDir, '_venv', 'Scripts', 'python.exe'), '插件内置环境')
    add(path.join(pluginDir, '_venv', 'bin', 'python'), '插件内置环境')
    add(path.join(pluginDir, '..', '..', '_venv', 'Scripts', 'python.exe'), '相邻 _venv')
    add(path.join(pluginDir, '..', '_venv', 'Scripts', 'python.exe'), '相邻 _venv')
  }
  // 系统里已装的 Python(绝对路径)排在裸命令前面:裸 python 可能只是商店存根
  for (const c of discoverInstalledPythons(refresh)) add(c.path, c.source)
  add('python', '系统 PATH')
  add('python3', '系统 PATH')
  add('py', '系统 PATH')
  return out
}

/** 针对检测结果给一句人话提示:3.14/3.15 太新,部分依赖(尤其跟 torch 走的 OCR/去字)可能还没出 wheel。 */
/**
 * 给面板下拉框用:按版本 + 缺依赖个数给出建议等级。
 * best=推荐 ok=能用 noDeps=缺依赖 tooNew=版本过新 bad=不支持
 */
export function classifyPythonOption(version, missing) {
  const min = Number(String(version || '').split('.')[1] || 0)
  if (!(min >= 9)) return 'bad'
  if (min >= 15) return 'tooNew'
  if (missing === 0) return (min >= 11 && min <= 13) ? 'best' : 'ok'
  return 'noDeps'
}

function pythonNoteFor(py) {
  if (!py || !py.ok) {
    return '未检测到 Python 3.9+。如果已经装了:重装时勾选 Add to PATH,或在上面「安装位置」里选中 python.exe 所在目录'
  }
  const min = Number(String(py.version || '').split('.')[1] || 0)
  if (min >= 15) {
    return `检测到 Python ${py.version}。标框/翻译/嵌字能跑,但 OCR 依赖里的 pyclipper、fugashi 官方还没有 3.15 的安装包(要自己装 C++ 编译工具才能编译),装 OCR 依赖会失败。要做 OCR 请换 3.12 或 3.13。`
  }
  if (min >= 14) {
    return `检测到 Python ${py.version}(较新)。个别依赖要最新版本才有安装包;装依赖报错就换 3.12 或 3.13`
  }
  return ''
}

function isCommandName(p) {
  return !path.isAbsolute(p) && !p.includes('/') && !p.includes('\\')
}

/**
 * 读 venv 的底座 Python(看 pyvenv.cfg 的 version / home)。
 * 依赖不通用:环境是用哪个版本建的,就只能跑那个版本的包。
 */
export function readVenvBase(dir) {
  const cfg = path.join(String(dir || ''), 'pyvenv.cfg')
  let txt = ''
  try { txt = readFileSync(cfg, 'utf8') } catch (e) { return null }
  const pick = (k) => {
    const m = new RegExp('^\\s*' + k + '\\s*=\\s*(.+)$', 'm').exec(txt)
    return m ? m[1].trim() : ''
  }
  const raw = pick('version') || pick('version_info')
  const home = pick('home') || pick('executable')
  if (!raw && !home) return null
  const mm = /^(\d+)\.(\d+)/.exec(raw)
  return { version: raw, majorMinor: mm ? `${mm[1]}.${mm[2]}` : '', home, cfg }
}

/** 探测可用的 Python:优先插件内置 venv → 配置 → 环境变量 → 系统 PATH。 */
export function resolveRuntime({ pythonPath, scriptsDir, toolScriptsDir, config, refresh } = {}) {
  const cfg = config || {}
  const pluginDir = toolScriptsDir ? path.dirname(toolScriptsDir) : null
  const cacheKey = [pythonPath, pluginDir, cfg.envDir || ''].join('|')
  let py = refresh ? null : _PY_CACHE.get(cacheKey)
  if (!py) {
    py = { path: cfg.pythonPath || 'python', version: '', source: '未找到', ok: false }
    for (const c of pythonCandidates({
      pythonPath: cfg.pythonPath || pythonPath, pluginDir, envDir: cfg.envDir, refresh: !!refresh,
    })) {
      if (!isCommandName(c.path) && !existsSync(c.path)) continue
      if (existsSync(c.path) || isCommandName(c.path)) {
        const p = probePython(c.path)
        if (p) {
          py = { ...p, source: c.source, ok: true }
          break
        }
      }
    }
    _PY_CACHE.set(cacheKey, py)
  }
  // 脚本目录:配置里若有完整工具链则用配置,否则用插件自带
  let sd = { dir: scriptsDir || '', source: '插件配置' }
  if (!sd.dir || !existsSync(path.join(sd.dir, 'ocr_regions.py'))) {
    sd = { dir: path.join(pluginDir || '.', 'scripts'), source: '插件自带' }
  }
  return { python: py, scripts: sd, pluginDir }
}

/** resolveRuntime 的异步版:探测 python 时不阻塞主线程。 */
export async function resolveRuntimeAsync({ pythonPath, scriptsDir, toolScriptsDir, config, refresh } = {}) {
  const cfg = config || {}
  const pluginDir = toolScriptsDir ? path.dirname(toolScriptsDir) : null
  const cacheKey = [pythonPath, pluginDir, cfg.envDir || ''].join('|')
  let py = refresh ? null : _PY_CACHE.get(cacheKey)
  if (!py) {
    py = { path: cfg.pythonPath || 'python', version: '', source: '未找到', ok: false }
    const tries = []
    for (const c of pythonCandidates({
      pythonPath: cfg.pythonPath || pythonPath, pluginDir, envDir: cfg.envDir, refresh: !!refresh,
    })) {
      if (!isCommandName(c.path) && !existsSync(c.path)) {
        tries.push({ path: c.path, source: c.source, skip: 'no-file' })
        continue
      }
      if (existsSync(c.path) || isCommandName(c.path)) {
        const errs = []
        const p = await probePythonAsync(c.path, errs)
        tries.push({ path: c.path, source: c.source, ok: !!p, version: p ? p.version : '', err: p ? '' : (errs[0] || 'null') })
        if (p) {
          py = { ...p, source: c.source, ok: true }
          break
        }
      }
    }
    if (refresh) {
      writeProbeLog({
        at: new Date().toISOString(),
        env: {
          LOCALAPPDATA: process.env.LOCALAPPDATA || '(空)',
          PROGRAMFILES: process.env.PROGRAMFILES || '(空)',
          SystemRoot: process.env.SystemRoot || '(空)',
          PATH: String(process.env.PATH || '').slice(0, 300),
        },
        discovered: discoverInstalledPythons(false),
        tries,
        chosen: { path: py.path, version: py.version, source: py.source, ok: !!py.ok },
      })
    }
    _PY_CACHE.set(cacheKey, py)
  }
  let sd = { dir: scriptsDir || '', source: '插件配置' }
  if (!sd.dir || !existsSync(path.join(sd.dir, 'ocr_regions.py'))) {
    sd = { dir: path.join(pluginDir || '.', 'scripts'), source: '插件自带' }
  }
  return { python: py, scripts: sd, pluginDir }
}

/** 检查依赖包(用 importlib.util.find_spec,不会真的加载 torch)。 */
export function checkDeps(pythonPath) {
  const code = 'import importlib.util,json;mods=' + JSON.stringify(DEP_MODULES.map((d) => d.pkg)) +
    ';print(json.dumps({m: bool(importlib.util.find_spec(m)) for m in mods}))'
  let map = {}
  try {
    const out = execFileSync(pythonPath, ['-c', code],
      { encoding: 'utf8', timeout: 60000, windowsHide: true, stdio: ['ignore', 'pipe', 'ignore'] })
    const lines = out.trim().split('\n')
    map = JSON.parse(lines[lines.length - 1])
  } catch (e) {
    map = {}
  }
  return DEP_MODULES.map((d) => ({ ...d, ok: !!map[d.pkg] }))
}

// checkDeps 的异步版 + 60 秒内存缓存(查依赖约 120ms,缓存后瞬间返回)
const _DEPS_CACHE = new Map()
const DEPS_TTL_MS = 60 * 1000

export async function checkDepsAsync(pythonPath) {
  const key = String(pythonPath || '')
  const hit = _DEPS_CACHE.get(key)
  const now = Date.now()
  if (hit && now - hit.at < DEPS_TTL_MS) return hit.value
  const code = 'import importlib.util,json;mods=' + JSON.stringify(DEP_MODULES.map((d) => d.pkg)) +
    ';print(json.dumps({m: bool(importlib.util.find_spec(m)) for m in mods}))'
  let map = {}
  try {
    const { stdout } = await execFileAsync(pythonPath, ['-c', code],
      { encoding: 'utf8', timeout: 60000, windowsHide: true, maxBuffer: 4 * 1024 * 1024 })
    const lines = String(stdout || '').trim().split('\n')
    map = JSON.parse(lines[lines.length - 1])
  } catch (e) {
    map = {}
  }
  const value = DEP_MODULES.map((d) => ({ ...d, ok: !!map[d.pkg] }))
  _DEPS_CACHE.set(key, { at: now, value })
  return value
}

/** 读图片宽高(用 venv 的 PIL,结果按「路径+大小+修改时间」缓存)。 */
const IMAGE_SIZE_CACHE = new Map()
function imageSizeOf(pythonPath, file) {
  try {
    const st = statSync(file)
    const key = file + '|' + st.size + '|' + st.mtimeMs
    const hit = IMAGE_SIZE_CACHE.get(key)
    if (hit) return hit
    const out = execFileSync(
      pythonPath,
      ['-c', 'import sys;from PIL import Image;im=Image.open(sys.argv[1]);print(im.size[0], im.size[1])', file],
      { encoding: 'utf8', timeout: 20000, windowsHide: true },
    )
    const parts = out.trim().split(/\s+/)
    const r = { w: parseInt(parts[0], 10) || 0, h: parseInt(parts[1], 10) || 0 }
    IMAGE_SIZE_CACHE.set(key, r)
    return r
  } catch (e) {
    return { w: 0, h: 0 }
  }
}

/** imageSizeOf 的异步版(算成本时要读 3 张图,同步会卡 450ms 左右)。 */
async function imageSizeOfAsync(pythonPath, file) {
  try {
    const st = statSync(file)
    const key = file + '|' + st.size + '|' + st.mtimeMs
    const hit = IMAGE_SIZE_CACHE.get(key)
    if (hit) return hit
    const { stdout } = await execFileAsync(
      pythonPath,
      ['-c', 'import sys;from PIL import Image;im=Image.open(sys.argv[1]);print(im.size[0], im.size[1])', file],
      { encoding: 'utf8', timeout: 20000, windowsHide: true },
    )
    const parts = String(stdout || '').trim().split(/\s+/)
    const r = { w: parseInt(parts[0], 10) || 0, h: parseInt(parts[1], 10) || 0 }
    IMAGE_SIZE_CACHE.set(key, r)
    return r
  } catch (e) {
    return { w: 0, h: 0 }
  }
}

export function createMangaDesk({ pythonPath: pythonPathCfg, scriptsDir: scriptsDirCfg, toolScriptsDir, runtimeEnv, config, getDirectoryPicker, getPluginManager, llm }) {
  const SETUP_HOME = os.homedir()
  const envDirCfg = () => readSetupCfg(SETUP_HOME).envDir
  // 用户手动指定的 Python(设置里的下拉框);空 = 自动
  const pythonPinCfg = () => readSetupCfg(SETUP_HOME).pythonPath
  const _rt0 = resolveRuntime({
    pythonPath: pythonPinCfg() || pythonPathCfg, scriptsDir: scriptsDirCfg, toolScriptsDir,
    config: { ...(config || {}), envDir: envDirCfg(), pythonPath: pythonPinCfg() || pythonPathCfg },
  })
  const pythonPath = _rt0.python.path
  const scriptsDir = _rt0.scripts.dir
  const PLUGIN_DIR = _rt0.pluginDir
  const scriptPath = (f) => path.join(scriptsDir, f)
  const toolPath = (f) => path.join(toolScriptsDir || scriptsDir, f)
  const jobs = new Map()
  const JOB_TTL = 3600 * 1000

  // ---------- OCR 兜底配置(manga_tool/_ocr_cfg.json) ----------
  // mode: off | empty(只补空框) | short(空+极短) | all(全部重读)
  const ocrCfgFile = () => path.join(scriptsDir, '_ocr_cfg.json')
  const OCR_DEFAULTS = { mode: 'empty', minChars: 1, maxPerBook: 30,
    shortAuto: true, shortMax: 5 }
  const OCR_MODES = ['off', 'empty', 'short', 'all']
  function readOcrCfg() {
    const d = loadJson(ocrCfgFile())
    const out = { ...OCR_DEFAULTS }
    if (d && typeof d === 'object') {
      if (OCR_MODES.includes(d.mode)) out.mode = d.mode
      if (Number.isFinite(Number(d.minChars))) out.minChars = Math.max(0, Math.min(20, Number(d.minChars)))
      if (Number.isFinite(Number(d.maxPerBook))) out.maxPerBook = Math.max(1, Math.min(500, Number(d.maxPerBook)))
      if (typeof d.shortAuto === 'boolean') out.shortAuto = d.shortAuto
      if (Number.isFinite(Number(d.shortMax))) out.shortMax = Math.max(1, Math.min(20, Number(d.shortMax)))
    }
    return out
  }
  function writeOcrCfg(patch) {
    const cur = readOcrCfg()
    const next = { ...cur }
    if (patch && OCR_MODES.includes(patch.mode)) next.mode = patch.mode
    if (patch && Number.isFinite(Number(patch.minChars))) next.minChars = Math.max(0, Math.min(20, Number(patch.minChars)))
    if (patch && typeof patch.shortAuto === 'boolean') next.shortAuto = patch.shortAuto
    if (patch && Number.isFinite(Number(patch.shortMax))) next.shortMax = Math.max(1, Math.min(20, Number(patch.shortMax)))
    if (patch && Number.isFinite(Number(patch.maxPerBook))) next.maxPerBook = Math.max(1, Math.min(500, Number(patch.maxPerBook)))
    const file = ocrCfgFile()
    mkdirSync(path.dirname(file), { recursive: true })
    writeFileSync(file, JSON.stringify(next, null, 2), 'utf8')
    return next
  }

  // ---------- 双端共享的界面设置(~/.manga-workflow/settings.json) ----------
  // sidebarEnabled  : 是否在 DSH 侧边栏显示「漫画工作台」入口(双端共享)
  // rememberPathWeb : 网页端是否记住上次文件夹(仅网页端改)
  // rememberPathDesktop: 桌面端是否记住上次文件夹(仅桌面端改)
  const uiSettingsFile = () => path.join(os.homedir(), '.manga-workflow', 'settings.json')
  const UI_DEFAULTS = { sidebarEnabled: true, bannerEnabled: true,
    rememberPathWeb: true, rememberPathDesktop: true, bubbleErase: true,
    sfxErase: false, workspaceDir: '',
    // 原文处理记忆(桌面端与网页端共用):coverMem/gpuMem 是对象,rememberErase 是开关
    rememberErase: true, coverMem: null, gpuMem: null }
  // 注意:UI_DEFAULTS 里是 null/对象 的键(coverMem/gpuMem)以前会被这两个函数直接丢掉,
  // 表现就是面板上点「直盖/抹除」毫无反应(存进去又被默认值覆盖)。这里统一按值类型放行。
  function uiValueOk(v) {
    if (v === null || v === undefined) return false
    const t = typeof v
    return t === 'boolean' || t === 'string' || t === 'number' || (t === 'object' && !Array.isArray(v))
  }
  function readUiSettings() {
    const d = loadJson(uiSettingsFile())
    const out = { ...UI_DEFAULTS }
    if (d && typeof d === 'object') {
      for (const k of Object.keys(d)) {
        if (k === 'file') continue
        if (uiValueOk(d[k])) out[k] = d[k]
      }
    }
    return out
  }
  function writeUiSettings(patch) {
    const file = uiSettingsFile()
    // 直接读原始对象:保留未来版本写入的未知键,避免回写时被抹掉
    const raw = loadJson(file)
    const base = (raw && typeof raw === 'object') ? { ...raw } : {}
    const next = { ...UI_DEFAULTS, ...base }
    // 只按「值类型合法」放行,不再限定必须是 UI_DEFAULTS 里的键;
    // 否则 coverMem/gpuMem 这种对象永远存不进去(面板点了没反应就是这个原因)。
    for (const k of Object.keys(patch || {})) {
      if (k === 'file') continue
      if (uiValueOk(patch[k])) next[k] = patch[k]
    }
    const merged = { ...base, ...next }
    mkdirSync(path.dirname(file), { recursive: true })
    writeFileSync(file, JSON.stringify(merged, null, 2), 'utf8')
    try { ensureWorkspaceGuide(String(next.workspaceDir || '')) } catch (e) { /* 忽略 */ }
    return next
  }


  // ---------- 工作区接管说明(给新 DSH 会话看的文件) ----------
  const WORKSPACE_GUIDE_NAME = 'DSH-接管说明.md'
  const workspaceGuideSource = () => fileURLToPath(new URL('../docs/workspace-guide.md', import.meta.url))
  // 生成/刷新 <工作区>\DSH-接管说明.md;返回路径(失败返回空串)
  function ensureWorkspaceGuide(ws) {
    try {
      const dir = String(ws || '').trim()
      if (!dir || !existsSync(dir)) return ''
      const src = workspaceGuideSource()
      if (!existsSync(src)) return ''
      const dst = path.join(dir, WORKSPACE_GUIDE_NAME)
      const body = readFileSync(src, 'utf8')
      if (existsSync(dst)) {
        try { if (readFileSync(dst, 'utf8') === body) return dst } catch (e) { /* 覆盖 */ }
      }
      writeFileSync(dst, body, 'utf8')
      return dst
    } catch (e) { return '' }
  }

  // ---------- 设置:识图用的视觉模型(modlens 的 ~/.modlens/config.json) ----------
  // modlens 是 DSH 读图用的桥,providers.openai 就是它的 OpenAI 兼容视觉后端。
  // 桌面端与网页端改的是同一个文件,所以能真正替换掉正在用的那家 API。
  const settingsFile = () => path.join(os.homedir(), '.modlens', 'config.json')
  const SETTINGS_DEFAULT = {
    model: 'kimi-k3',
    apiBase: 'https://api.moonshot.cn/v1',
    apiKey: '',
  }
  function maskKey(k) {
    if (!k) return ''
    if (k.length <= 8) return '****'
    return k.slice(0, 4) + '****' + k.slice(-4)
  }
  function readSettings() {
    const d = loadJson(settingsFile())
    const prov = (d && typeof d === 'object' && d.providers && typeof d.providers === 'object')
      ? d.providers
      : {}
    const v = (prov.openai && typeof prov.openai === 'object') ? prov.openai : {}
    return {
      model: typeof v.model === 'string' && v.model ? v.model : SETTINGS_DEFAULT.model,
      apiBase: typeof v.baseUrl === 'string' && v.baseUrl ? v.baseUrl : SETTINGS_DEFAULT.apiBase,
      apiKey: typeof v.apiKey === 'string' ? v.apiKey : SETTINGS_DEFAULT.apiKey,
    }
  }
  function writeSettings(v) {
    const file = settingsFile()
    let d = loadJson(file)
    if (!d || typeof d !== 'object') d = {}
    if (!d.providers || typeof d.providers !== 'object') d.providers = {}
    const cur = (d.providers.openai && typeof d.providers.openai === 'object') ? d.providers.openai : {}
    d.providers.openai = {
      ...cur,
      baseUrl: v.apiBase,
      apiKey: v.apiKey,
      model: v.model,
      // 保留 modlens 的其它字段;缺省时给一份可用默认
      structuredOutput: cur.structuredOutput !== false,
      extraBody: cur.extraBody || { thinking: { type: 'disabled' } },
    }
    mkdirSync(path.dirname(file), { recursive: true })
    writeFileSync(file, JSON.stringify(d, null, 2), 'utf8')
  }
  function publicSettings(v) {
    return {
      model: v.model,
      apiBase: v.apiBase,
      apiKeySet: !!v.apiKey,
      apiKeyHint: maskKey(v.apiKey),
      file: settingsFile(),
      provider: 'openai',
    }
  }

  // ---------- 项目库:源目录只读,工作数据放工作区 ----------
  function wsDir() {
    try { return String(readUiSettings().workspaceDir || '').trim() } catch (e) { return '' }
  }

  // 取(必要时创建)这本书的项目目录;没设置工作区时抛 PROJECT_NO_WORKSPACE
  function projDir(folder) {
    const p = ensureProject(wsDir(), folder)
    try { touchProject(p) } catch (e) { /* ignore */ }
    return p.dir
  }

  function projInfo(folder) {
    try {
      const p = ensureProject(wsDir(), folder)
      return {
        ok: true, name: p.name, dir: p.dir, workspace: p.workspace,
        doneDir: ensureDoneDir(p), isNew: p.isNew, migrated: p.migrated,
      }
    } catch (e) {
      return { ok: false, code: e.code || 'PROJECT_ERROR', error: String((e && e.message) || e) }
    }
  }

  async function infra(workRoot) {
    const py = await pickPythonAsync()
    const deps = await checkDepsAsync(py.path)
    const items = [
      { label: 'Python 环境' + (py.version ? '(' + py.version + ')' : ''), ok: !!py.version },
      ...deps.map((d) => ({ label: d.label, ok: d.ok })),
    ]
    return {
      workRoot,
      items,
      missing: items.filter((i) => !i.ok).map((i) => i.label),
      pythonPath: py.path,
      pythonSource: py.source,
      scriptsDir,
      scriptsSource: _rt0.scripts.source,
    }
  }

  function pickPython(refresh) {
    const rt = resolveRuntime({
      pythonPath: pythonPinCfg() || pythonPathCfg, scriptsDir: scriptsDirCfg, toolScriptsDir,
      config: { ...(config || {}), envDir: envDirCfg(), pythonPath: pythonPinCfg() || pythonPathCfg }, refresh,
    })
    if (refresh) _PY_CACHE.clear()
    return rt.python
  }

  /** 异步版 pickPython(面板命中率最高的一个慢点,改完主线程不再被卡)。 */
  async function pickPythonAsync(refresh) {
    const rt = await resolveRuntimeAsync({
      pythonPath: pythonPinCfg() || pythonPathCfg, scriptsDir: scriptsDirCfg, toolScriptsDir,
      config: { ...(config || {}), envDir: envDirCfg(), pythonPath: pythonPinCfg() || pythonPathCfg }, refresh,
    })
    if (refresh) _PY_CACHE.clear()
    return rt.python
  }

  function installDeps(tier, onData) {
    const envDir = envDirCfg()
    const v = validateEnvDir(envDir)
    if (!v.valid) {
      onData && onData('[错误] ' + v.reason + '\n')
      return Promise.resolve({ code: -1, out: '', err: v.reason })
    }
    const runCmd = (cmd, args) => new Promise((resolve) => {
      let out = ''
      let err = ''
      let child
      try {
        child = spawn(cmd, args, {
          env: { ...process.env, ...(runtimeEnv || {}), MANGA_ENV_DIR: envDir },
          windowsHide: true,
        })
      } catch (e) {
        return resolve({ code: -1, out: '', err: String(e) })
      }
      child.stdout.on('data', (d) => { out += d.toString(); onData && onData(d.toString()) })
      child.stderr.on('data', (d) => { err += d.toString(); onData && onData(d.toString()) })
      child.on('close', (code) => resolve({ code, out, err }))
      child.on('error', (e) => resolve({ code: -1, out, err: err + String(e) }))
    })
    const venvPy = process.platform === 'win32'
      ? path.join(envDir, 'Scripts', 'python.exe')
      : path.join(envDir, 'bin', 'python')
    const py = pickPython()
    return (async () => {
      if (!existsSync(venvPy)) {
        onData && onData('[1/3] 创建独立运行环境:' + envDir + '\n')
        try { mkdirSync(envDir, { recursive: true }) } catch (e) { /* 已存在 */ }
        const base = py.ok ? py.path : 'python'
        const r = await runCmd(base, ['-m', 'venv', envDir])
        if (r.code !== 0) {
          onData && onData('[错误] 创建环境失败,可能该目录不可写或没有安装 Python\n')
          return r
        }
      }
      const target = existsSync(venvPy) ? venvPy : py.path
      onData && onData('[2/3] 升级 pip\n')
      await runCmd(target, ['-m', 'pip', 'install', '--upgrade', 'pip'])
      // 依赖清单可能只存在于插件自带 scripts 目录(工作区的 manga_tool 只有 .py),
      // 所以按「配置的脚本目录 → 实际生效目录 → 插件自带 → 工具目录」依次找。
      const reqDirs = []
      const addReqDir = (d) => { if (d && reqDirs.indexOf(d) < 0) reqDirs.push(d) }
      addReqDir(scriptsDir)
      addReqDir(_rt0.scripts && _rt0.scripts.dir)
      addReqDir(path.join(PLUGIN_DIR || '.', 'scripts'))
      addReqDir(toolScriptsDir)
      let req = ''
      for (const d of reqDirs) {
        const p = path.join(d, 'requirements-' + tier + '.txt')
        if (existsSync(p)) { req = p; break }
      }
      if (!req) {
        return { code: -1, out: '', err: '缺少依赖清单 requirements-' + tier + '.txt,找过:' + reqDirs.join(' / ') }
      }
      onData && onData('[3/3] 安装 ' + tier + ' 依赖(可能需要几分钟)\n')
      const r2 = await runCmd(target, ['-m', 'pip', 'install', '-r', req])
      _PY_CACHE.clear()
      return r2
    })()
  }

  function launchDesktop(folder) {
    // 用 pythonw 启动桌面标框工具(无控制台窗口)
    const scriptsRoot = scriptsDir
    const toolPy = path.join(scriptsRoot, 'mark_tool.py')
    if (!existsSync(toolPy)) return { ok: false, error: `找不到 mark_tool.py: ${toolPy}` }
    let py = pythonPath
    const pyw = pythonPath.replace(/python\.exe$/i, 'pythonw.exe')
    if (existsSync(pyw)) py = pyw
    const args = [toolPy]
    if (folder && existsSync(folder)) args.push(folder)
    // 桌面工具也走项目库:通过 MANGA_DATA_DIR 告诉它数据(框/译文/成品)放在哪
    let dataDir = ''
    try { dataDir = projDir(folder) } catch (e) { dataDir = '' }
    const childEnv = { ...process.env }
    if (dataDir) childEnv.MANGA_DATA_DIR = dataDir
    try {
      const child = spawn(py, args, {
        cwd: scriptsRoot,
        detached: true,
        stdio: 'ignore',
        windowsHide: false,
        env: childEnv,
      })
      child.unref()
      return { ok: true, pid: child.pid, python: py, target: folder || '' }
    } catch (e) {
      return { ok: false, error: String((e && e.message) || e) }
    }
  }

  async function status(folder) {
    const pages = listPages(folder)
    const pd = projDir(folder)
    const regions = loadJson(path.join(pd, 'regions.json'))
    const ocr = loadJson(path.join(pd, 'ocr_text.json'))
    const trans = loadJson(path.join(pd, 'trans.json'))
    let boxes = 0
    let sfx = 0
    let translated = 0
    let ocrCount = 0
    const rows = pages.map((p) => {
      const b = Array.isArray(regions[p.page]) ? regions[p.page] : []
      const o = Array.isArray(ocr[p.page]) ? ocr[p.page] : []
      const t = Array.isArray(trans[p.page]) ? trans[p.page] : []
      const nSfx = b.filter((x) => x && x.sfx).length
      const nTr = t.filter((x) => typeof x === 'string' && x.trim()).length
      boxes += b.length
      sfx += nSfx
      translated += nTr
      ocrCount += o.filter((x) => typeof x === 'string' && x.trim()).length
      return {
        page: p.page,
        file: p.file,
        boxes: b.length,
        sfx: nSfx,
        ocr: o.filter((x) => typeof x === 'string' && x.trim()).length,
        translated: nTr,
      }
    })
    return {
      folder,
      pageCount: pages.length,
      boxes,
      sfx,
      dialogue: boxes - sfx,
      ocr: ocrCount,
      translated,
      pages: rows,
    }
  }

  // ---------------- DSH 模型翻译(ctx.llm.stream,免 API Key) ----------------
  function llmReady() {
    try {
      return !!(llm && typeof llm.stream === 'function' && typeof llm.listProviders === 'function')
    } catch (e) {
      return false
    }
  }

  async function pickDshRoute() {
    const providers = await llm.listProviders()
    const rows = []
    for (const p of providers || []) {
      let models = []
      try {
        models = await llm.listModels(p.id)
      } catch (e) {
        models = []
      }
      for (const m of models || []) rows.push({ provider: p.id, model: m.id })
    }
    if (!rows.length) return null
    const prefer = rows.find((r) => /deepseek/i.test(r.provider) && /flash/i.test(r.model))
      || rows.find((r) => /deepseek/i.test(r.provider))
      || rows[0]
    return prefer
  }

  async function llmTranslateTexts(texts, route) {
    const sys = '你是资深漫画汉化译员。把给的日文台词逐条翻译成简体中文:口语自然、符合角色语气、'
      + '保留情绪标点、人名统一。只输出一个 JSON 字符串数组,长度与输入一致,不要解释。'
    let out = ''
    const stream = llm.stream({
      provider: route.provider,
      model: route.model,
      messages: [
        { role: 'system', content: [{ type: 'text', text: sys }] },
        { role: 'user', content: [{ type: 'text', text: JSON.stringify({ texts }, null, 0) }] },
      ],
    })
    for await (const chunk of stream) {
      if (!chunk) continue
      if (chunk.type === 'text-delta' && typeof chunk.text === 'string') out += chunk.text
      else if (chunk.type === 'text' && typeof chunk.text === 'string') out += chunk.text
    }
    const t = String(out).trim()
    let arr = null
    try {
      const v = JSON.parse(t.replace(/^```[a-z]*\s*|```$/g, '').trim())
      if (Array.isArray(v)) arr = v.map(String)
    } catch (e) { /* 尝试抠数组 */ }
    if (!arr) {
      const i = t.indexOf('[')
      const j = t.lastIndexOf(']')
      if (i >= 0 && j > i) {
        try {
          const v = JSON.parse(t.slice(i, j + 1))
          if (Array.isArray(v)) arr = v.map(String)
        } catch (e) { /* ignore */ }
      }
    }
    if (!arr || arr.length !== texts.length) {
      throw new Error('模型返回格式异常(条数 ' + (arr ? arr.length : '?') + '/' + texts.length + ')')
    }
    return arr
  }

  async function dshTranslateFolder(folder, onlyPage, onData, overwrite) {
    if (!llmReady()) throw new Error('当前环境没有可用的 DSH 模型接口')
    const route = await pickDshRoute()
    if (!route) throw new Error('没有找到可用的 DSH 模型')
    if (onData) onData(`[DSH 翻译] 使用模型:${route.provider} / ${route.model}\n`)
    const _pd = projDir(folder)
    const regions = loadJson(path.join(_pd, 'regions.json'))
    const ocr = loadJson(path.join(_pd, 'ocr_text.json'))
    const transFile = path.join(_pd, 'trans.json')
    const trans = loadJson(transFile)
    const pages = onlyPage ? [onlyPage] : Object.keys(regions).filter((p) => (regions[p] || []).length)
    let done = 0
    for (const page of pages) {
      const texts = ocr[page] || []
      const boxes = regions[page] || []
      const row = Array.isArray(trans[page]) ? trans[page].slice() : []
      while (row.length < boxes.length) row.push('')
      const todo = []
      for (let i = 0; i < boxes.length; i++) {
        if (i >= texts.length || !String(texts[i] || '').trim()) continue
        if (overwrite === false) {
          if (!String(row[i] || '').trim()) todo.push(i)
        } else {
          todo.push(i)
        }
      }
      if (todo.length) {
        try {
          const zh = await llmTranslateTexts(todo.map((i) => String(texts[i])), route)
          todo.forEach((i, k) => { row[i] = zh[k] })
          done += todo.length
          if (onData) onData(`[DSH 翻译] ${page}: ${todo.length} 条完成\n`)
        } catch (e) {
          if (onData) onData(`[DSH 翻译] ${page} 失败:${String((e && e.message) || e)}\n`)
        }
      }
      trans[page] = row
    }
    try {
      writeFileSync(transFile, JSON.stringify(trans, null, 1), 'utf8')
    } catch (e) {
      throw new Error('写入 trans.json 失败:' + String((e && e.message) || e))
    }
    return done
  }

  // ---------------- 本机 DSH 翻译桥(桌面端 → host → ctx.llm) ----------------
  const BRIDGE_FILE = path.join(os.homedir(), '.manga-workflow', 'host.json')
  let _bridge = null
  let _bridgeError = ''

  function startDshBridge() {
    if (_bridge) return _bridge
    const token = randomBytes(16).toString('hex')
    const server = createServer((req, res) => {
      const send = (code, obj) => {
        try {
          res.writeHead(code, { 'Content-Type': 'application/json' })
          res.end(JSON.stringify(obj))
        } catch (e) { /* ignore */ }
      }
      if (req.method === 'GET' && req.url && req.url.startsWith('/ping')) {
        return send(200, { ok: true, llm: llmReady() })
      }
      if (req.headers['x-manga-token'] !== token) return send(403, { error: 'bad token' })
      if (req.method === 'POST' && req.url && req.url.startsWith('/open-embed')) {
        // 体检:改用 readBody(有 8MB 上限),原来手动拼接请求体没有上限
        readBody(req).then((raw) => {
          let body = {}
          try { body = JSON.parse(raw || '{}') } catch { /* 空请求体 */ }
          try {
            const f = path.join(os.homedir(), '.manga-workflow', 'pending_embed.json')
            writeFileSync(f, JSON.stringify({ folder: body.folder || '', at: new Date().toISOString() }, null, 1))
            send(200, { ok: true })
          } catch (e) { send(500, { ok: false, error: String(e) }) }
        }).catch((e) => send(413, { ok: false, error: '请求体过大或读取失败: ' + String((e && e.message) || e) }))
        return
      }
      // 面板接口代理:桌面端设置页复用网页端同一套 /manga-desk/* 路由
      if (req.url && req.url.startsWith('/manga-desk/')) {
        try {
          const u = new URL(req.url, 'http://localhost')
          Promise.resolve(handle(req, res, u)).catch((e) => send(500, { error: String((e && e.message) || e) }))
        } catch (e) {
          send(400, { error: String((e && e.message) || e) })
        }
        return
      }
      if (req.method === 'POST' && req.url && req.url.startsWith('/translate-dsh')) {
        // 体检:改用 readBody(有 8MB 上限)
        readBody(req).then(async (raw) => {
          let body = {}
          try { body = JSON.parse(raw || '{}') } catch { /* 空请求体 */ }
          const dir = body.folder
          if (!llmReady()) return send(503, { error: 'DSH 的 LLM 未就绪,不能翻译' })
          if (!dir || !existsSync(dir)) return send(400, { error: '文件夹不存在' })
          try {
            const n = await dshTranslateFolder(dir, body.page || null, () => {}, body.overwrite !== false)
            return send(200, { ok: true, done: n })
          } catch (e) {
            return send(500, { ok: false, error: String((e && e.message) || e) })
          }
        }).catch((e) => send(413, { ok: false, error: '请求体过大或读取失败: ' + String((e && e.message) || e) }))
        return
      }
      send(404, { error: 'not found' })
    })
    server.on('error', (e) => {
      // 体检:端口被占用/权限不足时原来静默失败,桌面端只看到「读取环境失败」查不到原因
      _bridgeError = String((e && (e.code || e.message)) || e)
      _bridge = null
    })
    server.listen(0, '127.0.0.1', () => {
      try {
        const port = server.address().port
        _bridgeError = ''
        mkdirSync(path.dirname(BRIDGE_FILE), { recursive: true })
        writeFileSync(BRIDGE_FILE, JSON.stringify({ port, token, pid: process.pid }), 'utf8')
      } catch (e) { /* ignore */ }
    })
    _bridge = server
    return _bridge
  }

  function stopDshBridge() {
    try {
      if (_bridge) _bridge.close()
    } catch (e) { /* ignore */ }
    _bridge = null
    try { if (existsSync(BRIDGE_FILE)) unlinkSync(BRIDGE_FILE) } catch (e) { /* ignore */ }
  }

  function eraseEnv() {
    const ui = readUiSettings()
    return {
      MANGA_BUBBLE_ERASE: ((ui.coverMem && ui.coverMem.body) || (ui.bubbleErase === false ? 'overlay' : 'cover')) === 'erase' ? '1' : '0',
      MANGA_SFX_ERASE: ((ui.coverMem && ui.coverMem.plain) || (ui.sfxErase === true ? 'erase' : 'overlay')) === 'erase' ? '1' : '0',
    }
  }

  async function runStep(folder, step, onData, jobId, opts) {
    const onlyPage = (opts && opts.page) ? String(opts.page) : ''
    const forceOverwrite = !!(opts && opts.overwrite)
    const pd = projDir(folder)   // 项目数据目录(框/译文/成品都在这里)
    const env = { ...runtimeEnv, MANGA_ENV_DIR: envDirCfg(), MANGA_DATA_DIR: pd, ...eraseEnv() }
    let args = null
    let label = step
    if (step === 'detect') {
      // 自动标框:mode=all 检测所有文字(气泡+拟声),bubble 只检气泡
      args = [scriptPath('detect_book.py'), folder, '--mode', config.detectMode === 'bubble' ? 'bubble' : 'all']
      if (onlyPage) args.push('--page', onlyPage)
    } else if (step === 'ocr') {
      args = [scriptPath('ocr_regions.py'), folder, '--lang', config.lang || 'ja']
      if (onlyPage) args.push('--page', onlyPage)
    } else if (step === 'translate') {
      // 按优先级选引擎:DSH 模型 / AI(高)> 免费(低)
      const tcfg0 = readTransCfg()
      const picked0 = Array.isArray(tcfg0.engines) && tcfg0.engines.length
        ? tcfg0.engines : ['ai', 'google', 'mymemory']
      if (picked0.includes('dsh') && llmReady()) {
        try {
          const n = await dshTranslateFolder(folder, onlyPage || null, onData, forceOverwrite || tcfg0.overwrite !== false)
          return { code: 0, out: `[DSH 翻译] 完成 ${n} 条\n`, err: '', label }
        } catch (e) {
          if (onData) onData(`[DSH 翻译] 失败,回退其它引擎:${String((e && e.message) || e)}\n`)
        }
      }
      const tcfg = readTransCfg()
      const dftAi = aiDefaults()
      const ai = { ...dftAi, ...(tcfg.ai || {}) }
      const aiReady = !!(ai.baseUrl && ai.apiKey && ai.model)
      const picked = (Array.isArray(tcfg.engines) && tcfg.engines.length)
        ? tcfg.engines : ['ai', 'google', 'mymemory']
      const freePicked = picked.filter((e) => e === 'google' || e === 'mymemory')
      let eng = []
      if (aiReady && picked.includes('ai')) eng.push('ai')
      if (freePicked.length) eng = eng.concat(freePicked)
      if (!eng.length) eng = freePicked.length ? freePicked : ['google', 'mymemory']
      if (picked.includes('dsh') && onData) {
        onData(String.fromCharCode(10) + '[提示] 「交给 DSH 会话翻译」仅在桌面端可用,网页端自动改用 AI/免费引擎' + String.fromCharCode(10))
      }
      args = [scriptPath('translate.py'), folder, '--engines', eng.join(','),
              '--from', config.lang || 'ja']
      if (forceOverwrite || tcfg.overwrite !== false) args.push('--overwrite')
      if (tcfg.proxy) args.push('--proxy', tcfg.proxy)
      if (onlyPage) args.push('--page', onlyPage)
    } else if (step === 'proofread') {
      args = [scriptPath('proofread.py'), folder, '--stage', 'pre', '--mode', config.proofMode || 'both']
      if (onlyPage) args.push('--page', onlyPage)
    } else if (step === 'embed') {
      args = [scriptPath('embed_regions.py'), folder,
              path.join(pd, 'regions.json'), path.join(pd, 'trans.json'), path.join(pd, 'out_lama')]
      if (config.lama) args.push('--lama')
      if (onlyPage) args.push('--page', onlyPage)
    } else if (step === 'bench') {
      args = [toolPath('bench.py'), folder, '--tools', scriptsDir]
      if (config.benchAll) args.push('--all')
    } else {
      return { code: -1, out: '', err: `未知步骤: ${step}` }
    }
    if (!existsSync(args[0])) return { code: -1, out: '', err: `找不到脚本: ${args[0]}` }
    const r = await runProcess(pythonPath, args, env, onData, jobId)
    let out = r.out
    let err = r.err
    let code = r.code

    // 嵌字完成后写一份报告(便于在对话里汇报/回看)
    if (step === 'embed') {
      try {
        const repDir = path.join(pd, 'out')
        mkdirSync(repDir, { recursive: true })
        const rep = path.join(repDir, 'embed_report.md')
        const tail = String(out || '').slice(-4000)
        writeFileSync(rep, [
          '# 嵌字报告', '',
          '- 时间:' + new Date().toLocaleString('zh-CN'),
          '- 文件夹:' + folder,
          '- 退出码:' + code,
          '', '## 日志(末段)', '', '```', tail, '```', '',
        ].join('\n'), 'utf8')
        out += '\n[报告] ' + rep + '\n'
        // 来源标注:把 provenance_report.md 一并带进日志,面板/对话都能看到
        try {
          const pv = path.join(pd, 'out', 'provenance_report.md')
          if (existsSync(pv)) out += '[来源]\n' + readFileSync(pv, 'utf8').slice(0, 2000) + '\n'
        } catch (e) { /* 忽略 */ }
        // 写入工作区 + 待汇报队列(供对话汇报)
        try {
          const ws = String(readUiSettings().workspaceDir || '').trim()
          if (ws) {
            mkdirSync(path.join(ws, 'manga_reports'), { recursive: true })
            const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)
            const book = path.basename(folder)
            const dst = path.join(ws, 'manga_reports', book + '_' + stamp + '.md')
            writeFileSync(dst, out.slice(-8000), 'utf8')
            writeFileSync(path.join(ws, 'pending_report.json'), JSON.stringify({
              folder, report: dst, at: new Date().toISOString(),
            }, null, 1), 'utf8')
            out += '[工作区] ' + dst + '\n'
          }
        } catch (e) { /* 忽略 */ }
        // 成品输出到 <工作区>/已完成/<书名>/(自动创建)
        if (code === 0) {
          try {
            const pj = ensureProject(wsDir(), folder)
            const done = ensureDoneDir(pj)
            const srcDir = path.join(pd, 'out_lama')
            mkdirSync(done, { recursive: true })
            let copied = 0
            if (existsSync(srcDir)) {
              for (const f of readdirSync(srcDir)) {
                if (!/\.(png|jpg|jpeg|webp)$/i.test(f)) continue
                copyFileSync(path.join(srcDir, f), path.join(done, f))
                copied++
              }
            }
            for (const md of ['README.md', 'readme.md']) {
              const rm = path.join(folder, md)
              if (existsSync(rm)) { copyFileSync(rm, path.join(done, md)); break }
            }
            out += `\n[成品] ${done}（${copied} 页）\n`
          } catch (e) {
            out += `\n[成品] 输出失败：${String((e && e.message) || e)}\n`
          }
        }
      } catch (e) { /* 报告失败不影响嵌字 */ }
    }

    // OCR 之后按配置接「视觉引擎兜底」
    if (step === 'ocr' && code === 0) {
      const oc = readOcrCfg()
      if (oc.mode && oc.mode !== 'off') {
        const fb = path.join(scriptsDir, 'ocr_fallback.py')
        if (existsSync(fb)) {
          // 自动兜底只补「空框」，并限时/限量，避免整本短句把 OCR 卡住
          const fbMode = oc.mode === 'all' || oc.mode === 'short' ? 'empty' : oc.mode
          const fbMax = Math.min(Number(oc.maxPerBook) || 8, 8)
          const fbArgs = [fb, folder, '--mode', fbMode,
            '--min-chars', String(oc.minChars),
            '--max', String(fbMax),
            '--short-auto', '0',
            '--budget', '240']
          if (config.lang) fbArgs.push('--lang', config.lang)
          const hdr = `\n--- OCR 兜底(mode=${fbMode}, 最多 ${fbMax} 框 / 240s) ---\n`
          if (onData) onData(hdr)
          out += hdr
          const r2 = await runProcess(pythonPath, fbArgs, env, onData, jobId)
          out += '\n' + r2.out
          err += r2.err
          if (r2.code !== 0) {
            out += '\n[提示] OCR 兜底未完成,但本地 OCR 已成功\n'
          }
        }
      }
    }
    return { code, out, err, label }
  }

  // 启动本机 DSH 翻译桥(供桌面端调用;只有插件 host 在 DSH 内运行时才有 llm)
  try { startDshBridge() } catch (e) { /* 忽略 */ }
  // 暴露给 index.js,便于 dispose 时关闭
  try {
    Object.defineProperty(desk, 'stopDshBridge', { value: stopDshBridge })
  } catch (e) { /* ignore */ }

  async function handle(req, res, url) {
    const folder = url.searchParams.get('folder') || ''
    const name = url.pathname.replace(/^\/manga-desk\/?/, '') || 'status'

    if (name === 'pick') {
      // 调用 DSH 的 directoryPicker 服务(capability.kind === 'native' 时可用)
      let dp = null
      try { dp = getDirectoryPicker ? getDirectoryPicker() : null } catch {}
      if (!dp || typeof dp.capability !== 'function') {
        return json(res, 400, { ok: false, error: '当前环境没有目录选择服务' })
      }
      const cap = dp.capability()
      if (cap.kind !== 'native' || typeof cap.pick !== 'function') {
        return json(res, 400, { ok: false, error: '当前环境不支持系统目录选择,请手动粘贴路径' })
      }
      const ac = new AbortController()
      const timer = setTimeout(() => ac.abort(), 5 * 60 * 1000)
      try {
        const picked = await cap.pick(ac.signal)
        return json(res, 200, { ok: !!picked, path: picked || '' })
      } catch (e) {
        return json(res, 200, { ok: false, path: '', error: String((e && e.message) || e) })
      } finally {
        clearTimeout(timer)
      }
    }

    if (name === 'launch' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw) } catch {}
      const r = launchDesktop(body.folder || folder)
      return json(res, r.ok ? 200 : 500, r)
    }

    // ---------- 设置 ----------
    if (name === 'settings') {
      if (req.method === 'POST') {
        const raw = await readBody(req)
        let body
        try { body = JSON.parse(raw) } catch { return json(res, 400, { error: '无效 JSON' }) }
        const cur = readSettings()
        const next = { ...cur }
        if (typeof body.model === 'string') next.model = body.model.trim()
        if (typeof body.apiBase === 'string') next.apiBase = body.apiBase.trim()
        // apiKey 留空表示不修改;clearKey=true 才会清空
        if (typeof body.apiKey === 'string' && body.apiKey.trim()) next.apiKey = body.apiKey.trim()
        if (body.clearKey === true) next.apiKey = ''
        try {
          writeSettings(next)
        } catch (e) {
          return json(res, 500, { error: '保存失败: ' + String((e && e.message) || e) })
        }
        return json(res, 200, { ok: true, settings: publicSettings(next) })
      }
      return json(res, 200, publicSettings(readSettings()))
    }

    if (name === 'settings/test' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw) } catch {}
      const cur = readSettings()
      // 显式传了字段就用传的值(空字符串=用户清空了,要报错);没传才回退到已保存值
      const model = String(body.model != null ? body.model : cur.model || '').trim()
      const base = String(body.apiBase != null ? body.apiBase : cur.apiBase || '').trim()
      const key = (typeof body.apiKey === 'string' && body.apiKey.trim()) ? body.apiKey.trim() : cur.apiKey
      if (!model) return json(res, 400, { ok: false, error: '请先填写模型名' })
      if (!base) return json(res, 400, { ok: false, error: '请先填写 API Base' })
      const url = base.replace(/\/+$/, '') + '/chat/completions'
      const t0 = Date.now()
      const ac = new AbortController()
      const timer = setTimeout(() => ac.abort(), 20000)
      try {
        const r = await fetch(url, {
          method: 'POST',
          headers: {
            'content-type': 'application/json',
            ...(key ? { authorization: `Bearer ${key}` } : {}),
          },
          body: JSON.stringify({
            model,
            messages: [{ role: 'user', content: 'ping' }],
            max_tokens: 8,
            stream: false,
          }),
          signal: ac.signal,
        })
        const text = await r.text()
        let data = null
        try { data = JSON.parse(text) } catch {}
        const latencyMs = Date.now() - t0
        if (!r.ok) {
          const msg = (data && data.error && (data.error.message || data.error.code)) || text.slice(0, 300) || ('HTTP ' + r.status)
          return json(res, 200, { ok: false, status: r.status, latencyMs, error: String(msg) })
        }
        const reply = data && data.choices && data.choices[0] && data.choices[0].message && data.choices[0].message.content
        return json(res, 200, {
          ok: true, status: r.status, latencyMs, model,
          reply: String(reply == null ? '' : reply).slice(0, 120),
        })
      } catch (e) {
        const cause = e && e.cause && (e.cause.message || e.cause.code)
        const msg = String((e && (e.name === 'AbortError' ? '请求超时(20s)' : e.message)) || e)
        return json(res, 200, {
          ok: false,
          latencyMs: Date.now() - t0,
          error: cause ? `${msg} (${cause})` : msg,
        })
      } finally {
        clearTimeout(timer)
      }
    }

    // ---------- 缓存 / 模型管理 ----------
    const cacheRoot = () => {
      try { return path.dirname(String(runtimeEnv.TORCH_HOME || '')) } catch { return '' }
    }
    function dirSizeMB(dir) {
      let total = 0
      const walk = (p) => {
        let st
        try { st = statSync(p) } catch { return }
        if (st.isDirectory()) {
          let names = []
          try { names = readdirSync(p) } catch { names = [] }
          for (const n of names) walk(path.join(p, n))
        } else {
          total += st.size
        }
      }
      walk(dir)
      return Math.round(total / (1024 * 1024) * 10) / 10
    }
    // 把一个模型目录拆成「可单独删除的单位」:
    // - 子项是文件 → 文件本身;
    // - 子项是目录、里面还有子目录 → 展开到那些子目录(例:_hfcache\hub\models--xxx);
    // - 子项目录里全是较大的文件 → 展开成单个文件(例:_easyocr\model\korean_g2.pth);
    // - 其余情况 → 整个子目录当一个单位。
    const BIG_FILE = 2 * 1024 * 1024
    function childUnits(dir) {
      const out = []
      let names = []
      try { names = readdirSync(dir) } catch { return out }
      const statOf = (p) => { try { return statSync(p) } catch { return null } }
      const pushUnit = (name, p, st) => {
        const sizeMB = Math.round(st.size / 1048576 * 10) / 10
        if (sizeMB > 0) out.push({ name, path: p, sizeMB })
      }
      for (const name of names) {
        const p = path.join(dir, name)
        const st = statOf(p)
        if (!st) continue
        if (!st.isDirectory()) { pushUnit(name, p, st); continue }
        if (name.startsWith('.')) continue
        let inner = []
        try { inner = readdirSync(p) } catch { inner = [] }
        const subDirs = []
        const files = []
        for (const n of inner) {
          const q = path.join(p, n)
          const s2 = statOf(q)
          if (!s2) continue
          if (s2.isDirectory()) { if (!n.startsWith('.')) subDirs.push({ n, q, s2 }) } else files.push({ n, q, s2 })
        }
        if (subDirs.length) {
          for (const d of subDirs) {
            const sizeMB = Math.round(dirSizeMB(d.q) * 10) / 10
            if (sizeMB > 0) out.push({ name: name + '\\' + d.n, path: d.q, sizeMB })
          }
        } else if (files.length && files.every((f) => f.s2.size >= BIG_FILE)) {
          for (const f of files) pushUnit(name + '\\' + f.n, f.q, f.s2)
        } else {
          const sizeMB = Math.round(dirSizeMB(p) * 10) / 10
          if (sizeMB > 0) out.push({ name, path: p, sizeMB })
        }
      }
      return out.sort((a, b) => b.sizeMB - a.sizeMB)
    }

    function cacheItems() {
      const root = cacheRoot()
      const items = [
        { key: 'lama_io', label: '嵌字临时文件(_lama_io)', kind: 'cache', dir: path.join(root, '_lama_io') },
        { key: 'preview', label: '工作区预览缓存', kind: 'cache', dir: path.join(root, '_preview_cache') },
        { key: 'torch', label: 'PyTorch / LaMa 模型', kind: 'model', dir: String(runtimeEnv.TORCH_HOME || '') },
        { key: 'hf', label: 'HuggingFace 模型', kind: 'model', dir: String(runtimeEnv.HF_HOME || '') },
        { key: 'easyocr', label: 'EasyOCR 模型', kind: 'model', dir: String(runtimeEnv.EASYOCR_MODULE_PATH || '') },
      ]
      const out = []
      for (const it of items) {
        if (!it.dir) continue
        let exists = false
        try { exists = existsSync(it.dir) } catch { exists = false }
        if (!exists) continue
        out.push({
          key: it.key, label: it.label, kind: it.kind, dir: it.dir,
          sizeMB: dirSizeMB(it.dir), children: childUnits(it.dir),
        })
      }
      return out
    }

    if (name === 'cache/info') {
      let items = []
      try { items = cacheItems() } catch (e) { return json(res, 500, { ok: false, error: String(e) }) }
      return json(res, 200, {
        ok: true, base: cacheRoot(), items,
        totalMB: Math.round(items.reduce((a, b) => a + b.sizeMB, 0) * 10) / 10,
      })
    }

    if ((name === 'cache/clear' || name === 'cache/clear-models') && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw) } catch { return json(res, 400, { ok: false, error: '无效 JSON' }) }
      const wanted = Array.isArray(body.keys) ? body.keys.map(String) : []
      const onlyModels = name === 'cache/clear-models'
      let items = []
      try { items = cacheItems() } catch (e) { return json(res, 500, { ok: false, error: String(e) }) }
      const targets = items.filter((it) => (onlyModels ? it.kind === 'model' : it.kind === 'cache')
        && wanted.includes(it.key))
      if (!targets.length) return json(res, 400, { ok: false, error: '没有选中可删除的项' })
      const done = []
      let freed = 0
      // 保护:项目库、成品、源书目录绝不允许被“清理缓存”删除
      const wsRoot = String(readUiSettings().workspaceDir || '').trim()
      const norm = (p) => path.resolve(String(p || '')).toLowerCase()
      const guarded = wsRoot
        ? [path.join(wsRoot, 'projects'), path.join(wsRoot, '已完成'), path.join(wsRoot, '工作区文件')].map(norm)
        : []
      const isGuarded = (dir) => {
        const d = norm(dir)
        if (!d) return true
        return guarded.some((g) => d === g || d.startsWith(g + path.sep) || g.startsWith(d + path.sep))
      }
      for (const it of targets) {
        if (isGuarded(it.dir)) {
          return json(res, 400, { ok: false, error: `拒绝删除受保护目录: ${it.label} (${it.dir})`, done })
        }
        const before = it.sizeMB
        try {
          rmSync(it.dir, { recursive: true, force: true })
          mkdirSync(it.dir, { recursive: true })
          done.push({ key: it.key, label: it.label, sizeMB: before })
          freed += before
        } catch (e) {
          return json(res, 500, { ok: false, error: `删除 ${it.label} 失败: ${String(e && e.message || e)}`, done })
        }
      }
      return json(res, 200, { ok: true, done, freedMB: Math.round(freed * 10) / 10 })
    }

    // 按「单个模型 / 单个版本」删除:只接受位于已识别模型目录之下的绝对路径
    if (name === 'cache/delete' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw) } catch { return json(res, 400, { ok: false, error: '无效 JSON' }) }
      const wanted = Array.isArray(body.paths) ? body.paths.map(String) : []
      if (!wanted.length) return json(res, 400, { ok: false, error: '没有选中可删除的项' })
      let items = []
      try { items = cacheItems() } catch (e) { return json(res, 500, { ok: false, error: String(e) }) }
      const roots = items.map((it) => path.resolve(it.dir).toLowerCase() + path.sep)
      const inside = (p) => {
        const q = path.resolve(p).toLowerCase()
        return roots.some((r) => q.startsWith(r))
      }
      const done = []
      let freed = 0
      for (const p of wanted) {
        const abs = path.resolve(p)
        if (!inside(abs)) return json(res, 400, { ok: false, error: '路径不在模型目录内,已拒绝: ' + p, done })
        let st
        try { st = lstatSync(abs) } catch { continue }
        if (st.isSymbolicLink()) return json(res, 400, { ok: false, error: '拒绝删除链接(可能是目录联接): ' + p, done })
        const sizeMB = st.isDirectory() ? dirSizeMB(abs) : Math.round(st.size / 1048576 * 10) / 10
        try {
          rmSync(abs, { recursive: true, force: true })
          done.push({ path: abs, sizeMB })
          freed += sizeMB
        } catch (e) {
          return json(res, 500, { ok: false, error: `删除失败: ${String((e && e.message) || e)}`, done })
        }
      }
      return json(res, 200, { ok: true, done, freedMB: Math.round(freed * 10) / 10 })
    }

    // ---- 版本更新检查(读 GitHub Releases 的 prerelease 标记) ----
    const RELEASES_API = 'https://api.github.com/repos/YiDaWuYi/dsh-manga-workflow/releases?per_page=20'
    const _UPD = { at: 0, list: [] }
    const UPD_TTL = 10 * 60 * 1000

    function currentVersion() {
      try { return String(JSON.parse(readFileSync(path.join(PLUGIN_DIR || '.', 'package.json'), 'utf8')).version || '') }
      catch (e) { return '' }
    }
    function cmpVer(a, b) {
      const pa = String(a || '').replace(/^v/, '').split('.').map((n) => parseInt(n, 10) || 0)
      const pb = String(b || '').replace(/^v/, '').split('.').map((n) => parseInt(n, 10) || 0)
      for (let i = 0; i < 3; i++) {
        const x = pa[i] || 0, y = pb[i] || 0
        if (x !== y) return x > y ? 1 : -1
      }
      return 0
    }
    async function fetchReleases(force) {
      const now = Date.now()
      if (!force && _UPD.list.length && now - _UPD.at < UPD_TTL) return _UPD.list
      const ctl = new AbortController()
      const timer = setTimeout(() => ctl.abort(), 15000)
      try {
        const r = await fetch(RELEASES_API, {
          headers: { 'User-Agent': 'dsh-manga-workflow', accept: 'application/vnd.github+json' },
          signal: ctl.signal,
        })
        if (!r.ok) throw new Error('GitHub 返回 HTTP ' + r.status)
        const arr = await r.json()
        if (!Array.isArray(arr)) throw new Error('GitHub 返回格式异常')
        const list = arr.filter((x) => x && x.tag_name).map((x) => ({
          tag: x.tag_name,
          version: String(x.tag_name).replace(/^v/, ''),
          name: x.name || x.tag_name,
          prerelease: !!x.prerelease,
          publishedAt: x.published_at || '',
          notes: String(x.body || '').slice(0, 500),
          asset: (Array.isArray(x.assets) ? x.assets : [])
            .map((a) => ({ name: a.name, size: a.size, url: a.browser_download_url }))[0] || null,
        }))
        _UPD.at = now
        _UPD.list = list
        return list
      } finally { clearTimeout(timer) }
    }

    if (name === 'update/check') {
      const force = /[?&]force=1/.test(String(req.url || ''))
      const cur = currentVersion()
      try {
        const list = await fetchReleases(force)
        const stable = list.find((x) => !x.prerelease) || null
        const latest = list[0] || null
        const cands = [stable, latest].filter(Boolean)
        const newest = cands.slice().sort((a, b) => cmpVer(b.version, a.version))[0] || null
        const status = newest ? (cmpVer(newest.version, cur) > 0 ? 'update' : 'latest') : 'unknown'
        return json(res, 200, {
          ok: true, current: cur, stable, latest, newest, status,
          checkedAt: Date.now(), releases: list.slice(0, 12),
        })
      } catch (e) {
        const msg = (e && e.name === 'AbortError') ? '连接 GitHub 超时(可能需要代理)' : String((e && e.message) || e)
        return json(res, 200, { ok: false, current: cur, error: msg, releases: [] })
      }
    }

    if (name === 'update/download' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const url = String(body.url || '')
      const fname = String(body.name || '').replace(/[\\/:*?"<>|]/g, '_')
      if (!/^https:\/\/github\.com\/YiDaWuYi\/dsh-manga-workflow\//.test(url)) {
        return json(res, 400, { ok: false, error: '只允许从本插件仓库下载' })
      }
      if (!/\.tgz$/i.test(fname)) return json(res, 400, { ok: false, error: '文件名不对(需要 .tgz)' })
      const ws = String(readUiSettings().workspaceDir || '').trim() || os.homedir()
      const dir = path.join(ws, 'dist')
      try { mkdirSync(dir, { recursive: true }) } catch (e) { /* 忽略 */ }
      const out = path.join(dir, fname)
      // 已经有同名的包就直接用(省一次下载)
      try {
        const st = statSync(out)
        if (st && st.size > 10 * 1024) {
          return json(res, 200, { ok: true, file: out, size: st.size, cached: true })
        }
      } catch (e) { /* 没有就继续下载 */ }
      // GitHub 直连在国内经常被掐断,按顺序再试几个加速镜像;成功的那个记下来,下次优先
      const MIRROR_FILE = path.join(os.homedir(), '.manga-workflow', 'download-mirror.json')
      const MIRROR_HOSTS = ['https://ghfast.top/', 'https://gh-proxy.com/', 'https://ghproxy.net/']
      const readMirror = () => { try { return Number(JSON.parse(readFileSync(MIRROR_FILE, 'utf8')).prefer) || 0 } catch (e) { return 0 } }
      const saveMirror = (i) => { try { mkdirSync(path.dirname(MIRROR_FILE), { recursive: true }); writeFileSync(MIRROR_FILE, JSON.stringify({ prefer: i })) } catch (e) { /* 忽略 */ } }
      const order = [0].concat(MIRROR_HOSTS.map((h, i) => i + 1))
      const prev = readMirror()
      if (prev > 0 && prev <= MIRROR_HOSTS.length) {
        const k = order.indexOf(prev)
        if (k > 0) { order.splice(k, 1); order.unshift(prev) }
      }
      // 四条线路同时起跑,谁先成功用谁(单条失败不影响其它;全部 40 秒内没有结果就报错)
      const targets = order.map((idx) => ({
        idx,
        label: idx === 0 ? 'GitHub' : MIRROR_HOSTS[idx - 1],
        url: idx === 0 ? url : (MIRROR_HOSTS[idx - 1] + url),
      }))
      const ctls = targets.map(() => new AbortController())
      const timers = ctls.map((c) => setTimeout(() => c.abort(), 40000))
      const tries = targets.map((t, i) => (async () => {
        const r = await fetch(t.url, { headers: { 'User-Agent': 'dsh-manga-workflow' }, signal: ctls[i].signal, redirect: 'follow' })
        if (!r.ok) throw new Error(t.label + ' → HTTP ' + r.status)
        const buf = Buffer.from(await r.arrayBuffer())
        if (buf.length < 10 * 1024) throw new Error(t.label + ' → 包太小(' + buf.length + ' 字节)')
        return { idx: t.idx, label: t.label, buf }
      })())
      let winner = null
      const failures = []
      try {
        winner = await Promise.any(tries)
      } catch (e) {
        const errs = (e && e.errors) || []
        for (const x of errs) {
          const msg = (x && x.name === 'AbortError') ? '超时' : String((x && x.message) || x)
          const cause = (x && x.cause && (x.cause.code || x.cause.message)) || ''
          failures.push(msg + (cause ? ' [' + cause + ']' : ''))
        }
      } finally {
        ctls.forEach((c) => { try { c.abort() } catch (e2) { /* 已经结束 */ } })
        timers.forEach((t) => clearTimeout(t))
      }
      if (!winner) {
        return json(res, 500, { ok: false, error: '下载失败:所有线路都不通(' + (failures.join('; ') || '超时') + ')。可先在浏览器手动下载,再把 tgz 放进 ' + dir })
      }
      try {
        writeFileSync(out, winner.buf)
        saveMirror(winner.idx)
        return json(res, 200, { ok: true, file: out, size: winner.buf.length, via: winner.label })
      } catch (e) {
        return json(res, 500, { ok: false, error: '下载成功但写文件失败: ' + String((e && e.message) || e) })
      }
      return json(res, 500, { ok: false, error: '下载失败:所有线路都不通(' + tried.join('; ') + ')。可先在浏览器手动下载,再把 tgz 放进 ' + dir })
    }

    // ---- 安装包缓存(dist 下的 tgz):列出 / 清理旧包 ----
    function _distDir() {
      const ws = String(readUiSettings().workspaceDir || '').trim() || os.homedir()
      return path.join(ws, 'dist')
    }
    function _pkgItems() {
      const dir = _distDir()
      const cur = currentVersion()
      const want = 'dsh-manga-workflow-' + cur + '.tgz'
      let names = []
      try { names = readdirSync(dir).filter((f) => /\.tgz$/i.test(f) && /^dsh-manga-workflow-/.test(f)) } catch (e) { names = [] }
      const items = []
      for (const n of names) {
        const f = path.join(dir, n)
        let bytes = 0
        try { bytes = statSync(f).size } catch (e) { continue }
        items.push({ name: n, file: f, bytes, mb: Math.round(bytes / 1048576 * 10) / 10, current: n === want })
      }
      items.sort((a, b) => b.bytes - a.bytes)
      return { dir, items, totalBytes: items.reduce((x, y) => x + y.bytes, 0), current: cur }
    }

    // ---- 一键安装:调用 DSH 的 pluginManager 服务把下载好的 tgz 装上 ----
    const _PLUGIN_NAME = 'dsh-manga-workflow'
    const _INSTALL_STATE = path.join(os.homedir(), '.manga-workflow', 'plugin-install.json')
    const _appNote = (a) => a === 'applied' ? '已生效'
      : a === 'restart-required' ? '需要重启 DSH 才生效'
        : a === 'overridden' ? '被更高优先级的设置覆盖'
          : a === 'cancelled' ? '已取消'
            : a === 'failed' ? '失败' : '未知结果'
    const _readInstallState = () => { try { return JSON.parse(readFileSync(_INSTALL_STATE, 'utf8')) } catch { return null } }
    const _writeInstallState = (s) => {
      try { mkdirSync(path.dirname(_INSTALL_STATE), { recursive: true }); writeFileSync(_INSTALL_STATE, JSON.stringify(s, null, 2)) } catch { /* 忽略 */ }
    }

    if (name === 'plugin/pkgs') {
      const info = _pkgItems()
      return json(res, 200, { ok: true, dir: info.dir, current: info.current, totalMB: Math.round(info.totalBytes / 1048576 * 10) / 10, items: info.items.map(({ name: n, bytes, mb, current }) => ({ name: n, bytes, mb, current })) })
    }
    if (name === 'plugin/clean-pkgs' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const info = _pkgItems()
      const keepCur = body.keepCurrent !== false
      const keepNames = new Set(info.items.filter((x) => (keepCur ? x.current : false)).map((x) => x.name))
      if (Array.isArray(body.keep)) body.keep.forEach((n) => keepNames.add(String(n)))
      const done = []
      for (const it of info.items) {
        if (keepNames.has(it.name)) continue
        try { unlinkSync(it.file); done.push({ name: it.name, mb: it.mb }) } catch (e) { /* 忽略单个失败 */ }
      }
      return json(res, 200, { ok: true, done, freedMB: Math.round(done.reduce((x, y) => x + y.mb, 0) * 10) / 10 })
    }
    if (name === 'plugin/available') {
      const pm = typeof getPluginManager === 'function' ? getPluginManager() : null
      if (!pm || typeof pm.installBundle !== 'function') return json(res, 200, { ok: true, available: false })
      try {
        const list = await pm.listBundles()
        const me = (Array.isArray(list) ? list : []).find((b) => b && b.name === _PLUGIN_NAME) || null
        return json(res, 200, {
          ok: true,
          available: true,
          current: me ? { version: me.version || '', enabled: !!me.enabled, source: me.source || '' } : null,
        })
      } catch (e) {
        return json(res, 200, { ok: true, available: true, error: String((e && e.message) || e) })
      }
    }

    if (name === 'plugin/install' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch { /* 空请求体 */ }
      const file = String(body.file || '').trim()
      if (!file) return json(res, 400, { ok: false, error: '缺少 file(安装包路径)' })
      if (!/\.tgz$/i.test(file)) return json(res, 400, { ok: false, error: '只支持 .tgz 安装包' })
      if (!existsSync(file)) return json(res, 400, { ok: false, error: '文件不存在: ' + file })
      // 体检:只允许装「工作区 dist」或「~/.manga-workflow」下的包,避免把任意路径的 tgz 塞进来
      {
        const absFile = path.resolve(file).toLowerCase()
        const ws = String(readUiSettings().workspaceDir || '').trim() || os.homedir()
        const allow = [path.join(ws, 'dist'), path.join(os.homedir(), '.manga-workflow')]
          .map((d) => path.resolve(d).toLowerCase() + path.sep)
        if (!allow.some((d) => absFile.startsWith(d))) {
          return json(res, 400, { ok: false, error: '安装包必须放在工作区 dist 目录里: ' + file })
        }
      }
      const pm = typeof getPluginManager === 'function' ? getPluginManager() : null
      if (!pm || typeof pm.installBundle !== 'function') {
        return json(res, 200, {
          ok: false,
          available: false,
          error: '当前 DSH 没有插件管理服务,请到插件管理里手动「移除 → 安装」',
        })
      }
      const st = {
        id: 'install-' + Date.now(),
        file,
        sizeMB: (() => { try { return Math.round((statSync(file).size || 0) / 1048576 * 10) / 10 } catch (e) { return 0 } })(),
        started: new Date().toISOString(),
        status: 'running',
        application: null,
        log: '已排队,马上开始…',
      }
      _writeInstallState(st)
      // 先回包,再在后台装:安装过程会把本插件重载,晚一点开工才不会丢掉这个响应
      json(res, 200, { ok: true, id: st.id, file, sizeMB: st.sizeMB })
      setTimeout(async () => {
        const lines = [st.log]
        const push = (t) => { lines.push(t); st.log = lines.join('\n'); _writeInstallState(st) }
        try {
          push('开始安装: ' + path.basename(file) + '(' + st.sizeMB + ' MB)')
          const r = await pm.installBundle(file, { enabled: true, saveExact: true })
          if (r && r.error) push('错误: ' + (r.error.code || '') + (r.error.diagnostic ? ' ' + r.error.diagnostic : ''))
          if (r && Array.isArray(r.warnings) && r.warnings.length) push('提示: ' + r.warnings.join('; '))
          if (r && Array.isArray(r.pendingBuilds) && r.pendingBuilds.length) push('待批准的构建脚本: ' + r.pendingBuilds.join(', '))
          st.application = (r && r.application) || null
          st.version = (r && r.version) || null
          st.status = (r && r.application === 'failed') ? 'failed' : 'done'
          push('结果: ' + _appNote(st.application) + (st.version ? '(版本 ' + st.version + ')' : ''))
        } catch (e) {
          st.status = 'failed'
          push('安装失败: ' + String((e && e.message) || e))
        }
        _writeInstallState(st)
      }, 400)
      return
    }

    if (name === 'plugin/install-status') {
      return json(res, 200, { ok: true, state: _readInstallState() })
    }

    if (name === 'settings/ui') {
      if (req.method === 'POST') {
        const raw = await readBody(req)
        let body = {}
        try { body = JSON.parse(raw) } catch { return json(res, 400, { error: '无效 JSON' }) }
        try {
          const next = writeUiSettings(body)
          return json(res, 200, { ok: true, settings: next })
        } catch (e) {
          return json(res, 500, { ok: false, error: '保存失败: ' + String((e && e.message) || e) })
        }
      }
      return json(res, 200, { ...readUiSettings(), file: uiSettingsFile() })
    }

    if (name === 'settings/vision-test' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw) } catch {}
      const cur = readSettings()
      const model = String(body.model != null ? body.model : cur.model || '').trim()
      const base = String(body.apiBase != null ? body.apiBase : cur.apiBase || '').trim()
      const key = (typeof body.apiKey === 'string' && body.apiKey.trim()) ? body.apiKey.trim() : cur.apiKey
      if (!model) return json(res, 400, { ok: false, error: '请先填写模型名' })
      if (!base) return json(res, 400, { ok: false, error: '请先填写 API Base' })
      const url = base.replace(/\/+$/, '') + '/chat/completions'
      const dataUrl = 'data:image/png;base64,' + makeVisionTestPng().toString('base64')
      const t0 = Date.now()
      const ac = new AbortController()
      const timer = setTimeout(() => ac.abort(), 30000)
      try {
        const r = await fetch(url, {
          method: 'POST',
          headers: {
            'content-type': 'application/json',
            ...(key ? { authorization: `Bearer ${key}` } : {}),
          },
          body: JSON.stringify({
            model,
            messages: [{
              role: 'user',
              content: [
                { type: 'text', text: '这张图里是什么形状、什么颜色?只回答"形状,颜色",例如:三角形,绿色' },
                { type: 'image_url', image_url: { url: dataUrl } },
              ],
            }],
            max_tokens: 40,
            stream: false,
          }),
          signal: ac.signal,
        })
        const text = await r.text()
        let data = null
        try { data = JSON.parse(text) } catch {}
        const latencyMs = Date.now() - t0
        if (!r.ok) {
          const msg = (data && data.error && (data.error.message || data.error.code)) || text.slice(0, 300) || ('HTTP ' + r.status)
          return json(res, 200, {
            ok: false, status: r.status, latencyMs,
            error: String(msg),
            hint: /image|vision|multimodal|content|modal/i.test(String(msg))
              ? '这个模型/接口可能不支持图片输入'
              : '',
          })
        }
        const replyRaw = data && data.choices && data.choices[0] && data.choices[0].message && data.choices[0].message.content
        const reply = String(replyRaw == null ? '' : replyRaw).slice(0, 200)
        const sawGreen = /绿|green|绿\b/i.test(reply)
        const sawTriangle = /三角|triangle|▲/i.test(reply)
        return json(res, 200, {
          ok: true, status: r.status, latencyMs, model, reply,
          visionOk: sawGreen && sawTriangle,
          visionPartial: sawGreen || sawTriangle,
          expected: '三角形,绿色',
        })
      } catch (e) {
        const cause = e && e.cause && (e.cause.message || e.cause.code)
        const msg = String((e && (e.name === 'AbortError' ? '请求超时(30s)' : e.message)) || e)
        return json(res, 200, {
          ok: false, latencyMs: Date.now() - t0,
          error: cause ? `${msg} (${cause})` : msg,
        })
      } finally {
        clearTimeout(timer)
      }
    }

    // 运行环境:状态(自动探测 Python + 依赖)
    if (name === 'setup/status') {
      const py = await pickPythonAsync(true)
      const deps = await checkDepsAsync(py.path)
      const missing = REQUIRED_SCRIPTS.filter((f) => !existsSync(path.join(scriptsDir, f)))
      const venvDir = path.join(PLUGIN_DIR || '.', '_venv')
      const venvPy = process.platform === 'win32'
        ? path.join(venvDir, 'Scripts', 'python.exe')
        : path.join(venvDir, 'bin', 'python')
      const reqs = {}
      for (const t of ['base', 'ocr', 'gpu']) {
        reqs[t] = existsSync(path.join(scriptsDir, 'requirements-' + t + '.txt'))
      }
      const envDir = envDirCfg()
      const envInfo = validateEnvDir(envDir)
      const envVenvPy = envDir
        ? (process.platform === 'win32'
            ? path.join(envDir, 'Scripts', 'python.exe')
            : path.join(envDir, 'bin', 'python'))
        : ''
      // 已存在的环境是用哪个 Python 建的?和当前选中的不一致就提示换目录
      const venvExists = envVenvPy ? existsSync(envVenvPy) : false
      const venvBase = venvExists ? readVenvBase(envDir) : null
      const pyMM = /^(\d+)\.(\d+)/.exec(String(py.version || ''))
      const curMM = pyMM ? `${pyMM[1]}.${pyMM[2]}` : ''
      const venvMismatch = !!(venvBase && venvBase.majorMinor && curMM
        && venvBase.majorMinor !== curMM)
      const envRoot = envDir ? path.parse(envDir).root : ''
      const suggestEnvDir = pyMM ? path.join(envRoot || 'E:\\', 'dsh-manga-env' + pyMM[2]) : ''
      return json(res, 200, {
        ok: true,
        python: py,
        pythonNote: pythonNoteFor(py),
        scripts: { dir: scriptsDir, source: _rt0.scripts.source, missing },
        deps,
        missingCount: deps.filter((d) => !d.ok).length,
        env: {
          dir: envDir,
          valid: envInfo.valid,
          reason: envInfo.reason,
          hasVenv: envVenvPy ? existsSync(envVenvPy) : false,
          suggestions: suggestEnvDirs(),
          file: setupCfgFile(SETUP_HOME),
        },
        venv: { dir: envDir || venvDir, exists: envVenvPy ? existsSync(envVenvPy) : false },
        // 环境底座与当前选中的 Python 是否一致(依赖不通用)
        venvBase: venvBase ? { version: venvBase.version, home: venvBase.home, mismatch: venvMismatch } : null,
        suggestEnvDir,
        requirements: reqs,
        pluginDir: PLUGIN_DIR,
        // 本机翻译桥状态(桌面端设置页据此提示「桥没起来」的具体原因)
        bridge: { ok: !!_bridge, error: _bridgeError },
      })
    }

    // 安装位置:GET 读取,POST 保存(禁止 C 盘)
    // ---- Python 环境(venv)管理:列出来 / 切过去 / 删掉 ----
    // 一个 venv 就是一个「版本的依赖」,互相独立;这里把它们当条目管理。
    function scanEnvs() {
      const cfg = readSetupCfg(SETUP_HOME)
      const ws = String(readUiSettings().workspaceDir || '').trim()
      const cands = []
      if (cfg.envDir) cands.push(cfg.envDir)
      if (ws) cands.push(path.join(ws, '_venv'))
      if (PLUGIN_DIR) cands.push(path.join(PLUGIN_DIR, '_venv'))
      for (const drive of ['C:\\', 'D:\\', 'E:\\', 'F:\\', 'G:\\']) {
        try {
          for (const n of readdirSync(drive)) {
            if (/^dsh-manga-env/i.test(n)) cands.push(path.join(drive, n))
          }
        } catch (e) { /* 无此盘 */ }
      }
      const out = []
      const seen = new Set()
      const activeDir = cfg.envDir ? path.resolve(cfg.envDir).toLowerCase() : ''
      for (const dir of cands) {
        const abs = path.resolve(dir)
        const key = abs.toLowerCase()
        if (seen.has(key)) continue
        seen.add(key)
        try { if (!statSync(abs).isDirectory()) continue } catch (e) { continue }
        const base = readVenvBase(abs)
        if (!base) continue
        const py = process.platform === 'win32'
          ? path.join(abs, 'Scripts', 'python.exe')
          : path.join(abs, 'bin', 'python')
        const hasPy = existsSync(py)
        let sizeMB = 0
        try { sizeMB = dirSizeMB(abs) } catch (e) { sizeMB = -1 }
        const isWsVen = ws ? key === path.resolve(path.join(ws, '_venv')).toLowerCase() : false
        out.push({
          dir: abs, python: hasPy ? py : '', version: base.version,
          majorMinor: base.majorMinor, baseHome: base.home,
          sizeMB, active: key === activeDir, workspace: isWsVen,
          deletable: key !== activeDir && !isWsVen && hasPy,
        })
      }
      out.sort((a, b) => (Number(b.active) - Number(a.active)) || (b.sizeMB - a.sizeMB))
      return { active: cfg.envDir || '', envs: out }
    }

    if (name === 'env/list') {
      try { return json(res, 200, { ok: true, ...scanEnvs() }) }
      catch (e) { return json(res, 500, { ok: false, error: String(e) }) }
    }

    if (name === 'env/use' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = String(body.dir || '').trim()
      if (!dir) return json(res, 400, { ok: false, error: '缺少目录' })
      const abs = path.resolve(dir)
      const py = process.platform === 'win32' ? path.join(abs, 'Scripts', 'python.exe') : path.join(abs, 'bin', 'python')
      if (!existsSync(py)) return json(res, 400, { ok: false, error: '这个目录里没有 python.exe' })
      writeSetupCfg(SETUP_HOME, { envDir: abs, pythonPath: py })
      _PY_CACHE.clear()
      _DEPS_CACHE.clear()
      return json(res, 200, { ok: true, envDir: abs, pythonPath: py })
    }

    if (name === 'env/delete' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = String(body.dir || '').trim()
      if (!dir) return json(res, 400, { ok: false, error: '缺少目录' })
      const abs = path.resolve(dir)
      const info = scanEnvs()
      const hit = info.envs.find((e) => e.dir.toLowerCase() === abs.toLowerCase())
      if (!hit) return json(res, 400, { ok: false, error: '没有这个环境' })
      if (!hit.deletable) {
        return json(res, 400, {
          ok: false,
          error: hit.active ? '这个环境正在使用中,先切到别的环境再删'
            : '工作区的 _venv 是默认环境,不支持在这里删除',
        })
      }
      let freed = hit.sizeMB
      // 体检:与 cache/delete 一致,拒绝删除目录联接/junction,避免删掉链接背后的真实目录
      try {
        const st = lstatSync(abs)
        if (st.isSymbolicLink()) {
          return json(res, 400, { ok: false, error: '拒绝删除链接(可能是目录联接): ' + abs })
        }
      } catch (e) {
        return json(res, 400, { ok: false, error: '环境目录已不存在: ' + abs })
      }
      try { rmSync(abs, { recursive: true, force: true }) } catch (e) {
        return json(res, 500, { ok: false, error: '删除失败: ' + String((e && e.message) || e) })
      }
      _PY_CACHE.clear()
      _DEPS_CACHE.clear()
      return json(res, 200, { ok: true, freedMB: freed })
    }

    if (name === 'setup/env') {
      if (req.method === 'POST') {
        const raw = await readBody(req)
        let body = {}
        try { body = JSON.parse(raw || '{}') } catch {}
        const dir = String(body.dir || '').trim()
        const v = validateEnvDir(dir)
        if (!v.valid) return json(res, 400, { ok: false, error: v.reason })
        writeSetupCfg(SETUP_HOME, { envDir: dir })
        _PY_CACHE.clear()
        return json(res, 200, { ok: true, envDir: dir })
      }
      const dir = envDirCfg()
      const v = validateEnvDir(dir)
      return json(res, 200, { envDir: dir, valid: v.valid, reason: v.reason, suggestions: suggestEnvDirs() })
    }

    // 列出这台机器上探测得到的 Python(带版本/来源/依赖情况),供面板手动选择
    if (name === 'python/list') {
      const cands = pythonCandidates({
        pythonPath: pythonPathCfg, pluginDir: PLUGIN_DIR, envDir: envDirCfg(), refresh: true,
      })
      const seen = new Set()
      const options = []
      for (const c of cands) {
        if (options.length >= 6) break
        const key = String(c.path).toLowerCase()
        if (seen.has(key)) continue
        seen.add(key)
        if (!isCommandName(c.path) && !existsSync(c.path)) continue
        const p = await probePythonAsync(c.path)
        if (!p) continue
        let missing = -1
        try {
          const deps = await checkDepsAsync(c.path)
          missing = deps.filter((d) => !d.ok).length
        } catch (e) { missing = -1 }
        options.push({
          path: c.path, source: c.source, version: p.version, missing,
          fit: classifyPythonOption(p.version, missing),
        })
      }
      const rank = { best: 0, ok: 1, noDeps: 2, tooNew: 3 }
      options.sort((a, b) => (rank[a.fit] - rank[b.fit]) || (a.missing - b.missing))
      const chosen = await pickPythonAsync(false)
      return json(res, 200, {
        ok: true, pinned: pythonPinCfg(), chosen: chosen.path, options,
      })
    }

    // 手动指定(或取消指定)用哪个 Python
    if (name === 'python/pick' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const p = String(body.path || '').trim()
      if (p && !existsSync(p) && !isCommandName(p)) {
        return json(res, 400, { ok: false, error: '这个路径不存在' })
      }
      if (p) {
        const r = await probePythonAsync(p)
        if (!r) return json(res, 400, { ok: false, error: '这个 Python 用不了(需要 3.9 以上的完整安装)' })
      }
      writeSetupCfg(SETUP_HOME, { pythonPath: p })
      _PY_CACHE.clear()
      _DEPS_CACHE.clear()
      return json(res, 200, { ok: true, pythonPath: p })
    }

    // 运行环境:一键安装依赖(base / ocr / gpu),返回 jobId 供轮询
    if (name === 'setup/install' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const tier = ['base', 'ocr', 'gpu'].includes(body.tier) ? body.tier : 'base'
      const id = 's' + Date.now().toString(36)
      const logDir = path.join(os.homedir(), '.manga-workflow')
      const logFile = path.join(logDir, 'install-' + tier + '-' + Date.now() + '.log')
      try { mkdirSync(logDir, { recursive: true }) } catch (e) { /* 已存在 */ }
      const stateFile = path.join(logDir, 'install-state.json')
      const writeState = (patch) => {
        try {
          const cur = (() => { try { return JSON.parse(readFileSync(stateFile, 'utf8')) } catch { return {} } })()
          writeFileSync(stateFile, JSON.stringify({ ...cur, ...patch }, null, 2), 'utf8')
        } catch (e) { /* 写不了就算了 */ }
      }
      writeState({ id, tier, started: Date.now(), status: 'running', logFile, code: null })
      const job = { id, step: 'setup:' + tier, folder: '', status: 'running', code: null,
                    log: '准备中…\n', started: Date.now(), logFile }
      jobs.set(id, job)
      installDeps(tier, (t) => {
        job.log += t
        try { appendFileSync(logFile, t) } catch (e) { /* 忽略 */ }
      })
        .then((r) => {
          job.status = 'done'
          job.code = r.code
          job.log += '\n' + (r.out || '') + (r.err || '')
          job.log += r.code === 0 ? '\n[完成] 依赖已安装,请点「重新检测」\n' : '\n[失败] 请查看上面的错误\n'
          writeState({ status: r.code === 0 ? 'done' : 'failed', code: r.code, ended: Date.now() })
        })
        .catch((e) => {
          job.status = 'error'
          job.log += '\n' + String((e && e.message) || e)
          writeState({ status: 'error', ended: Date.now() })
        })
      return json(res, 200, { ok: true, jobId: id, tier, logFile })
    }

  // ---------- 文字翻译引擎配置(双端共享 ~/.manga-workflow/trans.json) ----------
  const TRANS_CFG_FILE = path.join(os.homedir(), '.manga-workflow', 'trans.json')

  function readTransCfg() {
    const d = { engines: ['ai'], proxy: '', ai: {}, overwrite: true }
    try {
      const j = JSON.parse(readFileSync(TRANS_CFG_FILE, 'utf8'))
      if (Array.isArray(j.engines) && j.engines.length) d.engines = j.engines
      if (typeof j.proxy === 'string') d.proxy = j.proxy
      if (typeof j.overwrite === 'boolean') d.overwrite = j.overwrite
      if (j.ai && typeof j.ai === 'object') d.ai = j.ai
    } catch (e) { /* 默认值 */ }
    return d
  }

  function writeTransCfg(patch) {
    const cur = readTransCfg()
    const next = { ...cur }
    if (Array.isArray(patch.engines) && patch.engines.length) next.engines = patch.engines
    if (typeof patch.proxy === 'string') next.proxy = patch.proxy
    if (typeof patch.overwrite === 'boolean') next.overwrite = patch.overwrite
    const ai = { ...(cur.ai || {}), ...(patch.ai || {}) }
    for (const k of Object.keys(ai)) {
      if (ai[k] === undefined || ai[k] === null) delete ai[k]
    }
    next.ai = ai
    try {
      mkdirSync(path.dirname(TRANS_CFG_FILE), { recursive: true })
      writeFileSync(TRANS_CFG_FILE, JSON.stringify(next, null, 2), 'utf8')
    } catch (e) { /* 忽略 */ }
    return next
  }

  // 从已配置的视觉引擎补默认 AI 翻译配置
  function aiDefaults() {
    try {
      const cfg = JSON.parse(readFileSync(path.join(os.homedir(), '.modlens', 'config.json'), 'utf8'))
      const pv = (cfg.providers || {}).openai || {}
      return { baseUrl: pv.baseUrl || '', model: pv.model || '', apiKey: pv.apiKey || '' }
    } catch (e) {
      return { baseUrl: '', model: '', apiKey: '' }
    }
  }

  async function testAiTrans(baseUrl, model, apiKey) {
    const t0 = Date.now()
    try {
      const url = String(baseUrl || '').replace(/\/+$/, '') + '/chat/completions'
      const r = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(apiKey ? { Authorization: 'Bearer ' + apiKey } : {}),
        },
        body: JSON.stringify({
          model,
          messages: [
            { role: 'system', content: '把日文翻译成简体中文,只输出译文。' },
            { role: 'user', content: 'これはテストです。' },
          ],
          max_tokens: 300,
          stream: false,
        }),
      })
      const ms = Date.now() - t0
      const text = await r.text()
      if (!r.ok) return { ok: false, message: `HTTP ${r.status} ${text.slice(0, 200)}` }
      let reply = ''
      try {
        const j = JSON.parse(text)
        const msg = ((j.choices || [{}])[0].message) || {}
        reply = msg.content || msg.reasoning_content || ''
      } catch (e) { /* ignore */ }
      const isZh = /[\u4e00-\u9fff]/.test(reply)
      return {
        ok: isZh, ms, reply: String(reply).slice(0, 60),
        message: isZh ? `翻译接口可用 ✅ ${ms}ms` : `接口通了但返回不是中文 ⚠️ ${String(reply).slice(0, 40)}`,
      }
    } catch (e) {
      return { ok: false, message: String((e && e.message) || e) }
    }
  }

    // 桌面端「确认嵌字」请求:GET → {folder} 并消费
    if (name === 'embed-request') {
      const f = path.join(os.homedir(), '.manga-workflow', 'pending_embed.json')
      if (!existsSync(f)) return json(res, 200, { pending: false })
      let d = {}
      try { d = JSON.parse(readFileSync(f, 'utf8')) } catch { d = {} }
      try { unlinkSync(f) } catch {}
      return json(res, 200, { pending: !!d.folder, folder: d.folder || '' })
    }

    // 项目信息:GET project?folder= → 项目名/数据目录/成品目录(会按需创建并自动导入旧数据)
    if (name === 'project') {
      const f = url.searchParams.get('folder') || folder
      if (!f || !existsSync(f)) return json(res, 400, { ok: false, error: '文件夹不存在' })
      const info = projInfo(f)
      if (!info.ok) return json(res, 200, info)
      let projects = []
      try { projects = listProjects(wsDir()) } catch (e) { projects = [] }
      return json(res, 200, { ...info, workspace: wsDir(), doneRoot: doneRoot(wsDir()), projectsRoot: projectsRoot(wsDir()) })
    }

    // 嵌字预览:GET preview?folder=&page= → 输出图(out/out_lama/preview),没有则回退原图
    if (name === 'preview') {
      const folder = url.searchParams.get('folder') || ''
      const page = url.searchParams.get('page') || ''
      if (!folder || !page || !existsSync(folder)) return json(res, 400, { error: '参数错误' })
      const exts = ['.png', '.webp', '.jpg', '.jpeg']
      let _pdp = ''
      try { _pdp = projDir(folder) } catch (e) { _pdp = '' }
      const dirs = _pdp
        ? [path.join(_pdp, 'out_lama'), path.join(_pdp, 'out'), path.join(_pdp, 'preview'), folder]
        : ['out', 'out_lama', 'preview', '']
      let found = null
      for (const d of dirs) {
        for (const ext of exts) {
          const f = _pdp ? path.join(d, page + ext) : path.join(folder, d, page + ext)
          if (existsSync(f)) { found = f; break }
        }
        if (found) break
      }
      if (!found) return json(res, 404, { error: '预览不存在(先嵌字)' })
      const ext = path.extname(found).toLowerCase()
      const mime = ext === '.png' ? 'image/png' : 'image/jpeg'
      try {
        const buf = readFileSync(found)
        res.writeHead(200, { 'Content-Type': mime, 'Cache-Control': 'no-store' })
        return res.end(buf)
      } catch (e) {
        return json(res, 500, { error: String((e && e.message) || e) })
      }
    }

    // 确认嵌字 → 交给当前对话执行:POST {folder} 写工作区请求文件
    if (name === 'embed-agent-request' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const ws = String(readUiSettings().workspaceDir || '').trim()
      if (!ws) return json(res, 400, { ok: false, error: '未设置嵌字工作区' })
      try {
        mkdirSync(ws, { recursive: true })
        writeFileSync(path.join(ws, 'pending_embed_request.json'), JSON.stringify({
          folder: body.folder || '', at: new Date().toISOString(), status: 'pending',
        }, null, 2), 'utf8')
        return json(res, 200, { ok: true, ws })
      } catch (e) { return json(res, 500, { ok: false, error: String(e) }) }
    }

    // 取消当前任务:POST {jobId?} → 杀进程树并标记 cancelled
    if (name === 'cancel' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      let target = body.jobId ? jobs.get(body.jobId) : null
      if (!target) {
        for (const j of jobs.values()) {
          if (j.status === 'running') { target = j; break }
        }
      }
      if (!target || target.status !== 'running') {
        return json(res, 200, { ok: false, error: '当前没有正在运行的任务' })
      }
      target.status = 'cancelled'
      target.code = -1
      target.log += '\n[取消] 用户取消了任务\n'
      let killed = 0
      const kids = jobChildren.get(target.id)
      if (kids) {
        for (const ch of kids) {
          try {
            spawn('taskkill', ['/T', '/F', '/PID', String(ch.pid)], { windowsHide: true })
            killed += 1
          } catch (e) { /* ignore */ }
        }
      }
      return json(res, 200, { ok: true, jobId: target.id, killed })
    }

    // 预计消耗:POST {folder, page?, scope: 'sfx'|'all'} → 框数 + 预估费用
    if (name === 'cost-estimate' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = body.folder || folder
      if (!dir || !existsSync(dir)) return json(res, 400, { ok: false, error: '文件夹不存在' })
      const _pd5 = projDir(dir)
      const reg = loadJson(path.join(_pd5, 'regions.json')) || {}
      const tr = loadJson(path.join(_pd5, 'trans.json')) || {}
      const scope = body.scope === 'all' ? 'all' : 'sfx'
      const pages = body.page ? [body.page] : Object.keys(reg)
      let boxes = 0, pagesHit = 0, todo = 0
      for (const pg of pages) {
        const bs = reg[pg] || []
        const row = tr[pg] || []
        let hit = 0
        for (let i = 0; i < bs.length; i++) {
          const b = bs[i]
          const isSfx = b.kind === 'plain' || b.sfx
          if (scope === 'sfx' && !isSfx) continue
          boxes += 1
          hit += 1
          if (!(row[i] && String(row[i]).trim())) todo += 1
        }
        if (hit) pagesHit += 1
      }
      // 实测标准(2026-11-20,本书):
      //   视觉识别 ≈ ¥0.004~0.02/框(取决于模型/裁剪大小;免费模型可为 0)
      //   DSH 翻译  ≈ ¥0.00058/框(实测 19 框 ¥0.011,输入 55/输出 34 tokens/框)
      //   本地嵌字  = ¥0
      const visMin = 0.004, visMax = 0.02
      const trUnit = 0.00058
      const visionMin = Math.round(boxes * visMin * 100) / 100
      const visionMax = Math.round(boxes * visMax * 100) / 100
      const transCost = Math.round(boxes * trUnit * 10000) / 10000
      const yuanMin = Math.round((visionMin + transCost) * 100) / 100
      const yuanMax = Math.round((visionMax + transCost) * 100) / 100
      return json(res, 200, { ok: true, scope, pages: pagesHit, boxes, todo,
        visionMin, visionMax, transCost, yuanMin, yuanMax,
        note: '视觉识别约 ¥0.004~0.02/框;DSH 翻译约 ¥0.00058/框;本地嵌字免费' })
    }

    function setProgress(job, pct, label) {
      const p = Math.max(0, Math.min(100, Math.round(pct)))
      job.progress = { pct: p, label }
      job.log += '\n[进度] ' + p + '% · ' + label + '\n'
    }

    function markSfxParticipate(dir, page, onlySfx) {
      const _pd6 = projDir(dir)
      const regF = path.join(_pd6, 'regions.json')
      const trF = path.join(_pd6, 'trans.json')
      const reg = loadJson(regF) || {}
      const tr = loadJson(trF) || {}
      let n = 0
      for (const pg of (page ? [page] : Object.keys(reg))) {
        const bs = reg[pg] || []
        const row = tr[pg] || []
        for (let i = 0; i < bs.length; i++) {
          const isSfx = bs[i].kind === 'plain' || bs[i].sfx
          const hasTr = row[i] && String(row[i]).trim()
          if (hasTr && (!onlySfx || isSfx) && bs[i].auto) { bs[i].auto = false; n += 1 }
        }
      }
      try { writeFileSync(regF, JSON.stringify(reg, null, 1), 'utf8') } catch (e) { /* ignore */ }
      return n
    }

    // 拟声词识别填词:视觉引擎读本页/整本拟声词 + DSH 翻译 + 设为参与嵌字
    if (name === 'dsh-sfx' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = body.folder || folder
      if (!dir) return json(res, 400, { error: '缺少 folder' })
      if (!llmReady()) return json(res, 400, { error: 'DSH 模型不可用' })
      const id = 'y' + Date.now().toString(36)
      const job = { id, step: 'dsh-sfx', folder: dir, status: 'running', code: null, log: '', started: Date.now() }
      jobs.set(id, job)
      ;(async () => {
        const env = { ...runtimeEnv, MANGA_ENV_DIR: envDirCfg(), MANGA_DATA_DIR: projDir(dir) }
        const args = [scriptPath('ocr_fallback.py'), dir, '--mode', 'sfx', '--force',
                      '--short-auto', '0']
        if (body.page) args.push('--page', body.page)
        if (config.lang) args.push('--lang', config.lang)
        setProgress(job, 5, '拟声词识别:准备')
        job.log += '[拟声词识别] 视觉引擎读取中…\n'
        const r = await runProcess(pythonPath, args, env, (t) => {
          job.log += t
          const m = /进度\s+(\d+)\/(\d+)/.exec(t)
          if (m) setProgress(job, 5 + 65 * (Number(m[1]) / Math.max(1, Number(m[2]))), '拟声词识别 ' + m[1] + '/' + m[2])
        }, job.id)
        job.log += '\n[拟声词识别] exit=' + r.code + '\n'
        setProgress(job, 72, '拟声词识别:完成')
        setProgress(job, 75, 'DSH 翻译中')
        job.log += '[DSH 翻译] 翻译拟声词…\n'
        const n = await dshTranslateFolder(dir, body.page || null, (t) => { job.log += t }, false)
        job.log += '[DSH 翻译] ' + n + ' 条\n'
        setProgress(job, 92, '设为参与嵌字')
        const m = markSfxParticipate(dir, body.page || null, true)
        job.log += '[参与嵌字] 新增 ' + m + ' 个拟声词框\n'
        setProgress(job, 100, '完成')
        job.code = 0
        job.status = 'done'
      })().catch((e) => { job.status = 'error'; job.code = 1; job.log += '\n[失败] ' + String((e && e.message) || e) })
      return json(res, 200, { ok: true, jobId: id })
    }

    // DSH 汉化模式:整本视觉识别 + DSH 翻译 + 校对 + 设为参与
    if (name === 'dsh-full' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = body.folder || folder
      if (!dir) return json(res, 400, { error: '缺少 folder' })
      if (!llmReady()) return json(res, 400, { error: 'DSH 模型不可用' })
      const id = 'z' + Date.now().toString(36)
      const job = { id, step: 'dsh-full', folder: dir, status: 'running', code: null, log: '', started: Date.now() }
      jobs.set(id, job)
      ;(async () => {
        const env = { ...runtimeEnv, MANGA_ENV_DIR: envDirCfg(), MANGA_DATA_DIR: projDir(dir) }
        setProgress(job, 1, '准备')
        const regAll = loadJson(path.join(projDir(dir), 'regions.json')) || {}
        const totalPages = Object.keys(regAll).filter((k) => (regAll[k] || []).length).length
        job.log += '[DSH 汉化] 1/4 视觉识别整本(' + totalPages + ' 页)…\n'
        const r1 = await runProcess(pythonPath,
          [scriptPath('ocr_fallback.py'), dir, '--mode', 'all', '--force', '--short-auto', '0'], env,
          (t) => {
            job.log += t
            const m = /进度\s+(\d+)\/(\d+)/.exec(t)
            if (m) setProgress(job, 3 + 52 * (Number(m[1]) / Math.max(1, Number(m[2]))),
              '视觉识别 ' + m[1] + '/' + m[2])
          }, job.id)
        job.log += '\n[DSH 汉化] 识别 exit=' + r1.code + '\n'
        setProgress(job, 58, '视觉识别完成')
        job.log += '[DSH 汉化] 2/4 DSH 翻译整本…\n'
        let donePages = 0
        const n = await dshTranslateFolder(dir, null, (t) => {
          job.log += t
          if (t.includes('[DSH 翻译]') && t.includes('条完成')) {
            donePages += 1
            setProgress(job, 58 + 27 * (donePages / Math.max(1, totalPages)),
              'DSH 翻译 ' + donePages + '/' + totalPages)
          }
        }, false)
        job.log += '[DSH 汉化] 翻译 ' + n + ' 条\n'
        setProgress(job, 87, '翻译完成')
        job.log += '[DSH 汉化] 3/4 设为参与嵌字…\n'
        const m = markSfxParticipate(dir, null, false)
        job.log += '[DSH 汉化] 参与 +' + m + ' 框\n'
        setProgress(job, 92, '设为参与嵌字完成')
        job.log += '[DSH 汉化] 4/4 校对…\n'
        const r2 = await runProcess(pythonPath,
          [scriptPath('proofread.py'), dir, '--stage', 'pre', '--mode', 'both'], env,
          (t) => { job.log += t }, job.id)
        job.log += '\n[DSH 汉化] 校对 exit=' + r2.code + '\n'
        setProgress(job, 100, '完成')
        job.code = 0
        job.status = 'done'
      })().catch((e) => { job.status = 'error'; job.code = 1; job.log += '\n[失败] ' + String((e && e.message) || e) })
      return json(res, 200, { ok: true, jobId: id })
    }

    // 嵌字前置体检:POST {folder, page?} → 对齐数组、清无效译文、标记艺术字
    if (name === 'preflight' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = body.folder || folder
      if (!dir || !existsSync(dir)) return json(res, 400, { ok: false, error: '文件夹不存在' })
      const args2 = [scriptPath('preflight.py'), dir]
      if (body.page) args2.push('--page', body.page)
      if (body.autoParticipate) args2.push('--auto-participate')
      const env2 = { ...runtimeEnv, MANGA_ENV_DIR: envDirCfg(), MANGA_DATA_DIR: projDir(dir) }
      const rr = await runProcess(pythonPath, args2, env2)
      let out2 = {}
      for (const ln of String(rr.out || '').split('\n')) {
        if (ln.trim().startsWith('{')) { try { out2 = JSON.parse(ln) } catch (e) {} }
      }
      return json(res, 200, { ok: rr.code === 0, ...out2, err: (rr.err || '').slice(-400) })
    }

    // 版本检测:GET ?force=1 → {current, latest, url, checkedAt, cached}
    if (name === 'version-check') {
      const cacheFile = path.join(os.homedir(), '.manga-workflow', 'version.json')
      const today = new Date().toISOString().slice(0, 10)
      const force = url.searchParams.get('force') === '1'
      let cur = ''
      try {
        const pkg = JSON.parse(readFileSync(fileURLToPath(new URL('../package.json', import.meta.url)), 'utf8'))
        cur = String(pkg.version || '')
      } catch (e) { cur = '' }
      let cache = {}
      try { cache = JSON.parse(readFileSync(cacheFile, 'utf8')) } catch (e) { cache = {} }
      if (!force && cache && cache.date === today && cache.latest) {
        return json(res, 200, { ok: true, current: cur, latest: cache.latest,
          stable: cache.stable || cache.latest, beta: cache.beta || cache.latest,
          url: cache.url || '', stableUrl: cache.stableUrl || cache.url || '',
          hasBetaUpdate: cache.hasBetaUpdate === true, hasStableUpdate: cache.hasStableUpdate === true,
          checkedAt: cache.checkedAt || '', cached: true })
      }
      try {
        const r = await fetch('https://api.github.com/repos/YiDaWuYi/dsh-manga-workflow/releases?per_page=10', {
          headers: { 'User-Agent': 'dsh-manga-version-check', Accept: 'application/vnd.github+json' },
        })
        if (!r.ok) throw new Error('HTTP ' + r.status)
        const arr = await r.json()
        const cmp = (a, b) => {
          const pa = String(a || '').split('.').map((x) => parseInt(x, 10) || 0)
          const pb = String(b || '').split('.').map((x) => parseInt(x, 10) || 0)
          for (let i = 0; i < 3; i++) { if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) - (pb[i] || 0) }
          return 0
        }
        const rels = (Array.isArray(arr) ? arr : [])
          .filter((x) => x && !x.draft && !x.prerelease)
          .map((x) => ({ ver: String(x.tag_name || '').replace(/^v/i, ''), url: x.html_url || '' }))
          .filter((x) => /^\d+\.\d+\.\d+$/.test(x.ver))
          .sort((a, b) => cmp(b.ver, a.ver))
        if (!rels.length) throw new Error('no releases')
        // 最新发布 = 测试版;往前两个版本 = 稳定版
        const beta = rels[0]
        const stable = rels[1] || rels[0]
        const out = { date: today, latest: beta.ver, beta: beta.ver, stable: stable.ver,
          url: beta.url, stableUrl: stable.url,
          hasBetaUpdate: cmp(beta.ver, cur) > 0,
          hasStableUpdate: cmp(stable.ver, cur) > 0,
          checkedAt: new Date().toISOString() }
        try { mkdirSync(path.dirname(cacheFile), { recursive: true }); writeFileSync(cacheFile, JSON.stringify(out, null, 1), 'utf8') } catch (e) { /* ignore */ }
        return json(res, 200, { ok: true, current: cur, cached: false, ...out })
      } catch (e) {
        return json(res, 200, { ok: false, current: cur, error: String((e && e.message) || e),
          latest: cache.latest || '', stable: cache.stable || '', cached: true })
      }
    }

    // 下载更新包:POST {channel: 'stable'|'beta'} → 下载对应 tarball 到 dist/ 或 ~/.manga-workflow/updates/
    if (name === 'update-download' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const channel = body.channel === 'beta' ? 'beta' : 'stable'
      try {
        const r = await fetch('https://api.github.com/repos/YiDaWuYi/dsh-manga-workflow/releases?per_page=10', {
          headers: { 'User-Agent': 'dsh-manga-update', Accept: 'application/vnd.github+json' },
        })
        if (!r.ok) throw new Error('HTTP ' + r.status)
        const arr = await r.json()
        const cmp = (a, b) => {
          const pa = String(a || '').split('.').map((x) => parseInt(x, 10) || 0)
          const pb = String(b || '').split('.').map((x) => parseInt(x, 10) || 0)
          for (let i = 0; i < 3; i++) { if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) - (pb[i] || 0) }
          return 0
        }
        const rels = (Array.isArray(arr) ? arr : [])
          .filter((x) => x && !x.draft && !x.prerelease)
          .sort((a, b) => cmp(String(b.tag_name || ''), String(a.tag_name || '')))
        if (!rels.length) throw new Error('没有可用发布')
        const rel = channel === 'beta' ? rels[0] : (rels[1] || rels[0])
        const ver = String(rel.tag_name || '').replace(/^v/i, '')
        const asset = (rel.assets || []).find((a) => /\.tgz$|\.tar\.gz$|\.zip$/i.test(a.name || ''))
        if (!asset) throw new Error('该版本没有安装包资产')
        const ws = String(readUiSettings().workspaceDir || '').trim()
        const baseDir = ws || path.join(os.homedir(), '.manga-workflow', 'updates')
        const destDir = ws ? path.join(ws, 'dist') : baseDir
        mkdirSync(destDir, { recursive: true })
        const dest = path.join(destDir, asset.name)
        const dl = await fetch(asset.browser_download_url, { headers: { 'User-Agent': 'dsh-manga-update' } })
        if (!dl.ok) throw new Error('下载失败 HTTP ' + dl.status)
        const buf = Buffer.from(await dl.arrayBuffer())
        writeFileSync(dest, buf)
        return json(res, 200, { ok: true, channel, version: ver, path: dest, bytes: buf.length,
          url: asset.browser_download_url, hint: '在插件管理里「移除 → 安装」该文件即可更新' })
      } catch (e) {
        return json(res, 200, { ok: false, error: String((e && e.message) || e) })
      }
    }

    // 嵌字工作区状态:GET → {dir, exists}
    if (name === 'workspace/status') {
      const dir = String(readUiSettings().workspaceDir || '').trim()
      const guide = dir && existsSync(dir) ? ensureWorkspaceGuide(dir) : ''
      return json(res, 200, { dir, exists: !!dir && existsSync(dir), guide })
    }
    // 确保工作区存在:POST {dir?} → {ok, dir, existed}
    if (name === 'workspace/ensure' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = String((body.dir || readUiSettings().workspaceDir || '')).trim()
      if (!dir) return json(res, 400, { ok: false, error: '未设置工作区目录' })
      try {
        const existed = existsSync(dir)
        mkdirSync(dir, { recursive: true })
        const guide = ensureWorkspaceGuide(dir)
        return json(res, 200, { ok: true, dir, existed, guide })
      } catch (e) {
        return json(res, 500, { ok: false, error: String((e && e.message) || e) })
      }
    }

    // 单页识图翻译兜底:视觉引擎读本页所有框 + DSH 模型翻译
    if (name === 'vision-page' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = body.folder || folder
      const page = body.page
      if (!dir || !page) return json(res, 400, { error: '缺少 folder/page' })
      if (!llmReady()) return json(res, 400, { error: 'DSH 模型不可用(需在 DSH 内运行插件)' })
      const id = 'v' + Date.now().toString(36)
      const job = { id, step: 'vision-page', folder: dir, status: 'running', code: null,
                    log: '', started: Date.now() }
      jobs.set(id, job)
      ;(async () => {
        const env = { ...runtimeEnv, MANGA_ENV_DIR: envDirCfg(), MANGA_DATA_DIR: projDir(dir) }
        const fb = scriptPath('ocr_fallback.py')
        const args = [fb, dir, '--mode', 'all', '--force', '--page', page, '--short-auto', '0']
        if (config.lang) args.push('--lang', config.lang)
        job.log += '[识图] 用视觉引擎读本页所有框…\n'
        const r = await runProcess(pythonPath, args, env, (t) => { job.log += t }, job.id)
        job.log += '\n[识图] exit=' + r.code + '\n'
        job.log += '[DSH 翻译] 提交 DSH 模型翻译…\n'
        const n = await dshTranslateFolder(dir, page, (t) => { job.log += t }, true)
        job.log += '\n[DSH 翻译] 完成 ' + n + ' 条\n'
        job.code = 0
        job.status = 'done'
      })().catch((e) => {
        job.status = 'error'
        job.code = 1
        job.log += '\n[失败] ' + String((e && e.message) || e)
      })
      return json(res, 200, { ok: true, jobId: id })
    }

    // DSH 模型翻译(免 Key):POST {folder, page?} → jobId,用 /job 轮询
    if (name === 'translate-dsh' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const dir = body.folder || folder
      if (!dir || !existsSync(dir)) return json(res, 400, { error: '文件夹不存在' })
      const id = 'd' + Date.now().toString(36)
      const job = { id, step: 'translate-dsh', folder: dir, status: 'running', code: null,
                    log: '', started: Date.now() }
      jobs.set(id, job)
      dshTranslateFolder(dir, body.page || null, (t) => { job.log += t }, body.overwrite !== false)
        .then((n) => { job.status = 'done'; job.code = 0; job.log += `\n[完成] 共 ${n} 条\n` })
        .catch((e) => { job.status = 'error'; job.code = 1; job.log += '\n[失败] ' + String((e && e.message) || e) })
      return json(res, 200, { ok: true, jobId: id })
    }

    // 文字翻译引擎配置(双端共享):GET 读取 / POST 保存 / trans-test 测试接口
    if (name === 'trans') {
      const cfg = readTransCfg()
      if (req.method === 'POST') {
        const raw = await readBody(req)
        let body = {}
        try { body = JSON.parse(raw || '{}') } catch {}
        const next = writeTransCfg({
          engines: Array.isArray(body.engines) ? body.engines : undefined,
          proxy: typeof body.proxy === 'string' ? body.proxy : undefined,
          overwrite: typeof body.overwrite === 'boolean' ? body.overwrite : undefined,
          ai: (body.ai && typeof body.ai === 'object') ? body.ai : undefined,
        })
        return json(res, 200, {
          ok: true, engines: next.engines, proxy: next.proxy,
          ai: { baseUrl: next.ai.baseUrl || '', model: next.ai.model || '',
                hasKey: !!next.ai.apiKey, keyMask: maskKey(next.ai.apiKey) },
        })
      }
      const dft = aiDefaults()
      return json(res, 200, {
        engines: cfg.engines, proxy: cfg.proxy, overwrite: cfg.overwrite !== false,
        ai: {
          baseUrl: cfg.ai.baseUrl || dft.baseUrl, model: cfg.ai.model || dft.model,
          hasKey: !!(cfg.ai.apiKey || dft.apiKey), keyMask: maskKey(cfg.ai.apiKey || dft.apiKey),
        },
        defaults: { baseUrl: dft.baseUrl || '', model: dft.model || '',
                    hasKey: !!dft.apiKey, keyMask: maskKey(dft.apiKey) },
        file: TRANS_CFG_FILE,
      })
    }

    if (name === 'trans-test' && req.method === 'POST') {
      const raw = await readBody(req)
      let body = {}
      try { body = JSON.parse(raw || '{}') } catch {}
      const cur = readTransCfg()
      const dft = aiDefaults()
      const baseUrl = String(body.baseUrl || cur.ai.baseUrl || dft.baseUrl || '').trim()
      const model = String(body.model || cur.ai.model || dft.model || '').trim()
      const apiKey = String(body.apiKey || cur.ai.apiKey || dft.apiKey || '').trim()
      if (!baseUrl || !model) return json(res, 400, { ok: false, message: '缺少接口地址或模型名' })
      const r = await testAiTrans(baseUrl, model, apiKey)
      return json(res, 200, r)
    }

    // 文字样式预设(styles.json,与桌面端/嵌字渲染共用)
    if (name === 'styles') {
      try {
        const f = path.join(scriptsDir, 'styles.json')
        const d = JSON.parse(readFileSync(f, 'utf8'))
        return json(res, 200, { presets: d.presets || [], note: d._note || '' })
      } catch (e) {
        return json(res, 500, { error: '读取样式失败: ' + String((e && e.message) || e) })
      }
    }

    // OCR 兜底阈值
    if (name === 'settings/ocr') {
      if (req.method === 'POST') {
        const raw = await readBody(req)
        let body = {}
        try { body = JSON.parse(raw) } catch { return json(res, 400, { error: '无效 JSON' }) }
        try {
          return json(res, 200, { ok: true, settings: writeOcrCfg(body) })
        } catch (e) {
          return json(res, 500, { ok: false, error: '保存失败: ' + String((e && e.message) || e) })
        }
      }
      return json(res, 200, { ...readOcrCfg(), file: ocrCfgFile(), modes: OCR_MODES })
    }

    // 成本预估:识图(外接视觉引擎)token 与嵌字(本地 GPU)耗时
    if (name === 'cost') {
      const folder = url.searchParams.get('folder') || ''
      const outTok = Math.max(0, parseInt(url.searchParams.get('out') || '400', 10) || 400)
      const longSide = Math.max(256, parseInt(url.searchParams.get('long') || '2048', 10) || 2048)
      const v = readSettings()
      const tokOf = (cw, chh) => {
        const sc = Math.min(1, longSide / Math.max(cw, chh))
        const fw = Math.max(1, Math.round(cw * sc))
        const fh = Math.max(1, Math.round(chh * sc))
        return Math.ceil(fw / 28) * Math.ceil(fh / 28)
      }
      let pageCount = 0
      let sizes = []
      let files = []
      if (folder && existsSync(folder)) {
        files = listPages(folder)
        pageCount = files.length
        // 采样最多 3 页(首/中/尾),避免只按第一页(可能是短页)估低
        const picks = files.length <= 3
          ? files
          : [files[0], files[Math.floor(files.length / 2)], files[files.length - 1]]
        sizes = (await Promise.all(
          picks.map((f) => imageSizeOfAsync(pythonPath, path.join(folder, f.file))),
        )).filter((sz) => sz.w > 0)
      }
      if (!sizes.length) sizes = [{ w: 1280, h: 1830 }]
      const toks = sizes.map((sz) => tokOf(sz.w, sz.h))
      const biggest = sizes.reduce((a, b) => (b.w * b.h > a.w * a.h ? b : a))
      const scale0 = Math.min(1, longSide / Math.max(biggest.w, biggest.h))
      const fittedW = Math.max(1, Math.round(biggest.w * scale0))
      const fittedH = Math.max(1, Math.round(biggest.h * scale0))
      const inTok = Math.round(toks.reduce((a, b) => a + b, 0) / toks.length)
      const inTokMax = Math.max.apply(null, toks)
      return json(res, 200, {
        model: v.model,
        apiBase: v.apiBase,
        pageCount,
        image: {
          width: biggest.w, height: biggest.h,
          fittedWidth: fittedW, fittedHeight: fittedH,
          longSide, sampled: sizes.length,
        },
        tokens: { input: inTok, inputMax: inTokMax, output: outTok },
        embed: {
          moneyPerPage: 0,
          secondsPerPage: 0.4,
          note: '本地 GPU / OpenCV,不产生 API 费用',
        },
        note: 'token 数为按 28px patch 的估算值;实际以各厂商计费口径为准',
      })
    }

    if (name === 'infra') {
      const root = url.searchParams.get('root')
      return json(res, 200, await infra(root || path.dirname(scriptsDir)))
    }

    if (name === 'failure-report') {
      // 读取 OCR/翻译失败报告(脚本在 OCR/兜底结束后自动写);没有则现算一次。
      // 用 spawnSync 而不是 execFileSync:脚本在「0 框」时返回 exit=2,execFileSync 会抛异常导致误报"没有报告"。
      const _frPage = url.searchParams.get('page') || ''
      const pd = projDir(folder)
      const py = await pickPythonAsync(true)
      const script = scriptPath('failure_report.py')
      const _runFR = (args) => {
        if (!(py && py.path && existsSync(script))) return { spawn: false, error: '找不到 Python 或 failure_report.py' }
        const r = spawnSync(py.path, [script, folder, ...args], {
          env: { ...process.env, MANGA_DATA_DIR: pd, PYTHONIOENCODING: 'utf-8' },
          windowsHide: true, timeout: 60000, encoding: 'utf8', maxBuffer: 8 * 1024 * 1024,
        })
        return { spawn: true, status: r.status, out: String(r.stdout || ''), err: String(r.stderr || ''), error: r.error ? String(r.error.message || r.error) : '' }
      }
      if (_frPage) {
        const r = _runFR(['--page', _frPage, '--print'])
        if (!r.spawn) return json(res, 500, { ok: false, error: r.error })
        const _ln = r.out.trim().split('\n').filter(Boolean).pop() || ''
        try {
          const j = JSON.parse(_ln)
          return json(res, 200, { ok: true, report: j, markdown: '', page: _frPage })
        } catch (e) {
          return json(res, 500, {
            ok: false,
            error: '现算失败:' + (r.error || r.err || _ln || '脚本无输出').toString().slice(0, 300),
          })
        }
      }
      const jp = path.join(pd, 'ocr_failure_report.json')
      const mp = path.join(pd, 'ocr_failure_report.md')
      if (!existsSync(jp)) _runFR([])   // 生成整本报告(忽略退出码)
      let j = null, md = ''
      try { j = JSON.parse(readFileSync(jp, 'utf8')) } catch (e) { j = null }
      try { md = readFileSync(mp, 'utf8') } catch (e) { md = '' }
      if (!j) {
        return json(res, 404, {
          ok: false, code: 'NO_REPORT',
          error: '这本还没生成失败报告:先跑一次「OCR识别」或「单页识图翻译」,或确认这本书确实没有失败框',
        })
      }
      return json(res, 200, { ok: true, report: j, markdown: md })
    }
    if (name === 'project-config') {
      // 项目级开关(目前:follow_style 样式跟随原文),读写项目 config.json
      const cfgPath = path.join(projDir(folder), 'config.json')
      const readCfg = () => {
        try {
          return JSON.parse(fs.readFileSync(cfgPath, 'utf8')) || {}
        } catch (e) { return {} }
      }
      if (req.method === 'POST') {
        let body = {}
        try { body = JSON.parse((await readBody(req)) || '{}') || {} } catch (e) { body = {} }
        const cfg = readCfg()
        if (typeof body.follow_style === 'boolean') cfg.follow_style = body.follow_style
        if (typeof body.sfx_erase === 'boolean') cfg.sfx_erase = body.sfx_erase
        try {
          fs.mkdirSync(path.dirname(cfgPath), { recursive: true })
          fs.writeFileSync(cfgPath, JSON.stringify(cfg, null, 1), 'utf8')
          send(res, 200, { ok: true, config: cfg })
        } catch (e) {
          send(res, 500, { ok: false, error: String((e && e.message) || e) })
        }
        return true
      }
      const cfg = readCfg()
      send(res, 200, {
        ok: true,
        config: cfg,
        follow_style: cfg.follow_style !== false,
        sfx_erase: cfg.sfx_erase === true,
      })
      return true
    }

    if (name === 'status') {
      if (!folder || !existsSync(folder)) return json(res, 400, { error: '文件夹不存在' })
      return json(res, 200, await status(folder))
    }

    if (name === 'image') {
      const page = url.searchParams.get('page') || ''
      const pageFile = listPages(folder).find((p) => p.page === page)
      if (!pageFile) return json(res, 404, { error: '找不到页面' })
      const full = path.join(folder, pageFile.file)
      const ext = path.extname(full).toLowerCase()
      const mime = ext === '.png' ? 'image/png'
        : ext === '.jpg' || ext === '.jpeg' ? 'image/jpeg'
        : ext === '.webp' ? 'image/webp' : 'application/octet-stream'
      res.statusCode = 200
      res.setHeader('content-type', mime)
      res.setHeader('cache-control', 'no-store')
      res.end(readFileSync(full))
      return
    }

    if (name === 'regions') {
      const page = url.searchParams.get('page') || ''
      const _pd8 = projDir(folder)
      const regions = loadJson(path.join(_pd8, 'regions.json'))
      const ocr = loadJson(path.join(_pd8, 'ocr_text.json'))
      const trans = loadJson(path.join(_pd8, 'trans.json'))
      return json(res, 200, {
        boxes: Array.isArray(regions[page]) ? regions[page] : [],
        texts: Array.isArray(ocr[page]) ? ocr[page] : [],
        trans: Array.isArray(trans[page]) ? trans[page] : [],
      })
    }

    if (name === 'save' && req.method === 'POST') {
      const raw = await readBody(req)
      let body
      try {
        body = JSON.parse(raw)
      } catch {
        return json(res, 400, { error: '无效 JSON' })
      }
      const page = body.page || ''
      // folder 优先取 body(前端 POST 只带 body,不带 query)
      const target = body.folder || folder
      if (!page) return json(res, 400, { error: '缺少 page' })
      if (!target || !existsSync(target)) return json(res, 400, { error: '文件夹不存在' })
      const rf = path.join(projDir(target), 'regions.json')
      const regions = loadJson(rf)
      regions[page] = Array.isArray(body.boxes) ? body.boxes : []
      writeFileSync(rf, JSON.stringify(regions, null, 1), 'utf8')
      // 只应用用户真正改过的文本(edits),避免用旧快照覆盖掉新跑出来的 OCR/译文
      if (Array.isArray(body.edits) && body.edits.length) {
        const of = path.join(target, 'ocr_text.json')
        const tf = path.join(target, 'trans.json')
        const ocr = loadJson(of)
        const trans = loadJson(tf)
        const oRow = Array.isArray(ocr[page]) ? ocr[page] : []
        const tRow = Array.isArray(trans[page]) ? trans[page] : []
        let changed = false
        for (const ed of body.edits) {
          const i = Number(ed && ed.i)
          if (!Number.isInteger(i) || i < 0) continue
          while (oRow.length <= i) oRow.push('')
          while (tRow.length <= i) tRow.push('')
          if (ed.orig !== undefined && String(ed.orig) !== String(oRow[i])) {
            oRow[i] = String(ed.orig)
            changed = true
          }
          if (ed.trans !== undefined && String(ed.trans) !== String(tRow[i])) {
            tRow[i] = String(ed.trans)
            changed = true
          }
        }
        if (changed) {
          ocr[page] = oRow
          trans[page] = tRow
          writeFileSync(of, JSON.stringify(ocr, null, 1), 'utf8')
          writeFileSync(tf, JSON.stringify(trans, null, 1), 'utf8')
        }
      }
      return json(res, 200, { ok: true })
    }

    if (name === 'run' && req.method === 'POST') {
      const raw = await readBody(req)
      let body
      try {
        body = JSON.parse(raw)
      } catch {
        return json(res, 400, { error: '无效 JSON' })
      }
      if (!body.folder || !existsSync(body.folder)) return json(res, 400, { error: '文件夹不存在' })
      // 异步启动,立即返回任务 id;前端轮询 /job 拿进度
      const id = 'j' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6)
      const job = { id, step: body.step, folder: body.folder, status: 'running', code: null, log: '', started: Date.now() }
      jobs.set(id, job)
      runStep(body.folder, body.step, (t) => { job.log += t }, job.id, { page: body.page || '' })
        .then((r) => {
          if (job.status === 'running') {
            job.status = 'done'
            job.code = r.code
            job.log = (r.out || '') + (r.err || '')
          }
        })
        .catch((e) => {
          job.status = 'error'
          job.log = String((e && e.message) || e)
        })
      for (const [k, v] of jobs) {
        if (Date.now() - v.started > JOB_TTL) jobs.delete(k)
      }
      return json(res, 200, { jobId: id, step: body.step })
    }

    if (name === 'job') {
      const id = url.searchParams.get('id') || ''
      const job = jobs.get(id)
      if (!job) return json(res, 404, { error: '任务不存在或已过期' })
      return json(res, 200, {
        id: job.id, step: job.step, status: job.status, code: job.code,
        log: job.log.length > 200000 ? job.log.slice(-200000) : job.log,
      })
    }

    // 面板被切走/刷新后回来时,用它找回还在跑的后台任务(装依赖等)
    if (name === 'job/active') {
      let found = null
      for (const j of jobs.values()) {
        if (j.status === 'running' && String(j.step || '').startsWith('setup:')) {
          if (!found || j.started > found.started) found = j
        }
      }
      if (found) {
        return json(res, 200, {
          ok: true,
          job: {
            id: found.id, step: found.step, tier: String(found.step).split(':')[1] || '',
            status: found.status, started: found.started, interrupted: false,
            logFile: found.logFile || '',
            log: found.log.length > 200000 ? found.log.slice(-200000) : found.log,
          },
        })
      }
      // 内存里没有 → 看磁盘上的记录:上次安装是不是被 DSH 重启打断了
      const stateFile = path.join(os.homedir(), '.manga-workflow', 'install-state.json')
      let st = null
      try { st = JSON.parse(readFileSync(stateFile, 'utf8')) } catch (e) { st = null }
      if (st && st.status === 'running' && Date.now() - Number(st.started || 0) < 24 * 3600 * 1000) {
        let tail = ''
        try {
          const txt = readFileSync(String(st.logFile || ''), 'utf8')
          tail = txt.length > 8000 ? txt.slice(-8000) : txt
        } catch (e) { tail = '' }
        try {
          writeFileSync(stateFile, JSON.stringify({ ...st, status: 'reported', reported: Date.now() }, null, 2), 'utf8')
        } catch (e) { /* 忽略 */ }
        return json(res, 200, {
          ok: true,
          job: {
            id: String(st.id || ''), step: 'setup:' + String(st.tier || 'base'), tier: String(st.tier || 'base'),
            status: 'error', code: -1, started: Number(st.started || 0), interrupted: true,
            logFile: String(st.logFile || ''),
            log: tail + '\n[中断] 上次安装没跑完(通常是安装时关掉/重启了 DSH)。日志文件:' + String(st.logFile || '') + '\n请再点一次安装。\n',
          },
        })
      }
      return json(res, 200, { ok: true, job: null })
    }

    return json(res, 404, { error: '未知接口' })
  }

  return { handle }
}
