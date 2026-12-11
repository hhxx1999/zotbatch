#!/usr/bin/env node
/**
 * 文献端-下载入库.mjs —— 合法 OA PDF 瀑布流下载 → Zotero 独立附件导入 → 自动题录识别 → 状态表输出
 *
 * 用法：
 *   node 文献端-下载入库.mjs --清单 <清单.md> [--出 <目录>] [--只下 N] [--库 http://127.0.0.1:23119] [--邮箱 <mailto>]
 *
 * 流程：
 *   1. 解析 Markdown 表格中的 DOI（跳过无 DOI 列的存疑/附录表，按小写 DOI 去重）
 *   2. 查 Zotero 本地库（/api/users/0/items/top?q=<DOI>&qmode=everything&limit=50）查重：
 *      - 命中 data.DOI 相同的顶层条目，或命中 data.url 含该 DOI 的顶层独立附件 → 标「已存在」跳过
 *   3. OA 瀑布流（OpenAlex → Unpaywall → Europe PMC，合法路径，不碰盗版/不绕反爬）：
 *      - 优先 repository(publishedVersion) > repository(acceptedVersion) > Europe PMC > publisher/journal > repository(submittedVersion)
 *      - 下载后严格校验前 5 字节为 %PDF-
 *   4. Zotero 独立附件上传与自动识别：
 *      - POST /connector/saveStandaloneAttachment（ASCII 安全 X-Metadata + 原始 PDF 字节）
 *      - POST /connector/getRecognizedItem（同 sessionID；200=成功，204=识别失败）
 *      - 导入后再次查重回读，写入状态表.json
 *
 * 失败/结果分类：已存在 / 无 OA / 下载失败 / 识别失败(204) / 成功（达 --只下 上限时记 跳过(达上限)）
 * 退出码：0 流程完成 ｜ 2 参数或清单错误 ｜ 3 Zotero 本地服务不可用
 */

import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'

const execFileAsync = promisify(execFile)

// ---------- 参数解析 ----------
const argv = process.argv.slice(2)
function getArg(flag, fallback = '') {
  const idx = argv.indexOf(flag)
  if (idx >= 0 && argv[idx + 1] && !argv[idx + 1].startsWith('--')) return argv[idx + 1]
  return fallback
}

const listPath = getArg('--清单') || argv.find((a) => !a.startsWith('--')) || ''
const outDir = getArg('--出', 'agy-文献端')
const limitRaw = getArg('--只下', '')
const downloadLimit = limitRaw ? Number(limitRaw) : Infinity
const zoteroBase = getArg('--库', 'http://127.0.0.1:23119').replace(/\/+$/, '')
const mail = getArg('--邮箱', 'zotero-pipeline@proton.me')

if (!listPath || !fs.existsSync(listPath)) {
  console.error('用法：node 文献端-下载入库.mjs --清单 <清单.md> [--出 <目录>] [--只下 N]')
  process.exit(2)
}
if (limitRaw && (!Number.isInteger(downloadLimit) || downloadLimit < 0)) {
  console.error('参数错误：--只下 必须为非负整数')
  process.exit(2)
}

const pdfDir = path.join(outDir, 'pdfs')
fs.mkdirSync(pdfDir, { recursive: true })

const USER_AGENT = `ZoteroLiteraturePipeline/1.0 (mailto:${mail})`
const CURL_BIN = process.platform === 'win32' ? 'curl.exe' : 'curl'
const MAX_PDF_BYTES = 100 * 1024 * 1024

// ---------- 工具函数 ----------
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

function normDoi(raw) {
  return String(raw || '')
    .trim()
    .replace(/^https?:\/\/(dx\.)?doi\.org\//i, '')
    .replace(/[.。]+$/, '')
    .toLowerCase()
}

function toAsciiJson(obj) {
  return JSON.stringify(obj).replace(/[^\x20-\x7E]/g, (ch) => {
    return '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0')
  })
}

function sha16OfBuffer(buf) {
  return crypto.createHash('sha256').update(buf).digest('hex').slice(0, 16)
}

function safeFileNameFromDoi(doi) {
  return doi.replace(/[^\w.-]+/g, '_') + '.pdf'
}

function cleanCell(s) {
  return String(s || '')
    .trim()
    .replace(/^`+|`+$/g, '')
    .replace(/^\*\*|\*\*$/g, '')
    .replace(/^\*|\*$/g, '')
    .trim()
}

// ---------- Markdown 文献清单解析 ----------
function parseMarkdownList(filePath) {
  const txt = fs.readFileSync(filePath, 'utf8').replace(/^\uFEFF/, '')
  const lines = txt.split(/\r?\n/)
  const records = []
  const seen = new Set()

  let headerCols = null
  let doiColIdx = -1
  let inTable = false

  for (const rawLine of lines) {
    const line = rawLine.trim()
    if (!line.startsWith('|')) {
      inTable = false
      headerCols = null
      doiColIdx = -1
      continue
    }

    const cells = line
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .split('|')
      .map((c) => c.trim())

    // 分隔行 |---|---|
    if (cells.every((c) => /^:?-{2,}:?$/.test(c))) {
      continue
    }

    // 表头识别
    if (!inTable) {
      inTable = true
      headerCols = cells.map((c) => c.toLowerCase())
      doiColIdx = headerCols.findIndex((c) => c === 'doi' || c.includes('doi'))
      continue
    }

    // 跳过没有 DOI 列的附录/存疑表
    if (doiColIdx < 0 && cells.length < 4) continue
    const targetCell = doiColIdx >= 0 ? cells[doiColIdx] || '' : line
    const m = targetCell.match(/10\.\d{4,9}\/[^\s`'"<>，,；;|]+/)
    if (!m) continue

    let doi = m[0].replace(/[.。]+$/, '')
    while (doi.endsWith(')') && doi.split(')').length > doi.split('(').length) {
      doi = doi.slice(0, -1)
    }
    const key = normDoi(doi)
    if (!key || seen.has(key)) continue
    seen.add(key)

    records.push({
      index: records.length + 1,
      doi,
      title: cleanCell(cells[0] || ''),
      authors: cleanCell(cells[1] || ''),
      year: cleanCell(cells[2] || ''),
      journal: cleanCell(cells[3] || ''),
    })
  }
  return records
}

// ---------- 外部 HTTP 请求（优先直连，传输错误时回退系统代理） ----------
async function curlRequest(url, { timeoutSec = 20, binary = false, outFile = '', mode = 'direct' } = {}) {
  const args = [
    ...(mode === 'direct' ? ['--noproxy', '*'] : []),
    ...(process.platform === 'win32' ? ['--ssl-no-revoke'] : []),
    '-sS',
    '-L',
    '--max-redirs', '8',
    '--connect-timeout', '10',
    '--max-time', String(timeoutSec),
    '-H', `User-Agent: ${USER_AGENT}`,
    '-H', binary ? 'Accept: application/pdf,application/octet-stream,*/*;q=0.8' : 'Accept: application/json,*/*;q=0.8',
  ]

  if (outFile) {
    args.push('-o', outFile, '-w', '%{http_code}\t%{content_type}\t%{size_download}\t%{url_effective}', url)
    const { stdout } = await execFileAsync(CURL_BIN, args, { encoding: 'utf8', maxBuffer: 4 * 1024 * 1024 })
    const [codeStr, ct, sizeStr, finalUrl] = stdout.trim().split('\t')
    return {
      status: Number(codeStr) || 0,
      contentType: ct || '',
      size: Number(sizeStr) || 0,
      finalUrl: finalUrl || url,
    }
  } else {
    args.push('-w', '\n__CURL_META__%{http_code}\t%{content_type}', url)
    const { stdout } = await execFileAsync(CURL_BIN, args, { encoding: 'utf8', maxBuffer: 32 * 1024 * 1024 })
    const idx = stdout.lastIndexOf('\n__CURL_META__')
    const body = idx >= 0 ? stdout.slice(0, idx) : stdout
    const meta = idx >= 0 ? stdout.slice(idx + '\n__CURL_META__'.length).trim() : '0\t'
    const [codeStr, ct] = meta.split('\t')
    return {
      status: Number(codeStr) || 0,
      contentType: ct || '',
      body: body.replace(/^\uFEFF/, ''),
    }
  }
}

async function fetchJsonSmart(url, timeoutSec = 15) {
  let lastErr = ''
  for (const mode of ['direct', 'proxy']) {
    try {
      const res = await curlRequest(url, { timeoutSec, mode })
      if (res.status >= 200 && res.status < 300) {
        return { ok: true, status: res.status, data: JSON.parse(res.body), mode }
      }
      if ([400, 401, 403, 404, 422].includes(res.status)) {
        return { ok: false, status: res.status, error: `HTTP ${res.status}`, mode }
      }
      lastErr = `HTTP ${res.status}`
    } catch (e) {
      lastErr = (e.stderr || e.message || String(e)).toString().trim().split(/\r?\n/)[0].slice(0, 120)
    }
  }
  return { ok: false, status: 0, error: lastErr || '请求失败' }
}

async function downloadFileSmart(url, destPath, timeoutSec = 45) {
  let lastMeta = { ok: false, status: 0, contentType: '', bytes: 0, error: '' }
  for (const mode of ['direct', 'proxy']) {
    const tmpPath = destPath + '.part'
    try {
      if (fs.existsSync(tmpPath)) fs.unlinkSync(tmpPath)
      const res = await curlRequest(url, { timeoutSec, binary: true, outFile: tmpPath, mode })
      if (res.status === 200 && fs.existsSync(tmpPath)) {
        const stat = fs.statSync(tmpPath)
        if (stat.size >= 1024 && stat.size <= MAX_PDF_BYTES) {
          const fd = fs.openSync(tmpPath, 'r')
          const headBuf = Buffer.alloc(8)
          fs.readSync(fd, headBuf, 0, 8, 0)
          fs.closeSync(fd)
          const headStr = headBuf.subarray(0, 5).toString('latin1')
          if (headStr === '%PDF-') {
            fs.renameSync(tmpPath, destPath)
            return {
              ok: true,
              status: res.status,
              contentType: res.contentType,
              bytes: stat.size,
              pdfHeader: headStr,
              finalUrl: res.finalUrl,
              mode,
            }
          }
          fs.unlinkSync(tmpPath)
          lastMeta = {
            ok: false,
            status: res.status,
            contentType: res.contentType,
            bytes: stat.size,
            error: `HTTP 200 非 PDF（Content-Type=${res.contentType || 'unknown'}）`,
          }
          // 返回 200 HTML 拦截页时直接不再重试同链接
          return lastMeta
        }
        fs.unlinkSync(tmpPath)
        lastMeta = { ok: false, status: res.status, contentType: res.contentType, bytes: stat.size, error: `文件大小异常(${stat.size} B)` }
        return lastMeta
      }
      if (fs.existsSync(tmpPath)) fs.unlinkSync(tmpPath)
      lastMeta = {
        ok: false,
        status: res.status,
        contentType: res.contentType,
        bytes: res.size || 0,
        error: `HTTP ${res.status}${res.status === 403 || res.status === 202 ? ' (WAF/Cloudflare 拦截)' : ''}`,
      }
      // 401/403/404/202 属于站点明确拒绝或反爬挑战，按礼貌抓取策略立即停止重试该 URL
      if ([202, 401, 403, 404, 410].includes(res.status)) {
        return lastMeta
      }
    } catch (e) {
      if (fs.existsSync(tmpPath)) fs.unlinkSync(tmpPath)
      lastMeta = {
        ok: false,
        status: 0,
        contentType: '',
        bytes: 0,
        error: (e.stderr || e.message || String(e)).toString().trim().split(/\r?\n/)[0].slice(0, 120),
      }
    }
  }
  return lastMeta
}

// ---------- Zotero 本地 API（全部用 Node 原生 fetch） ----------
async function checkZoteroAlive() {
  try {
    const r = await fetch(`${zoteroBase}/connector/ping`, { signal: AbortSignal.timeout(5000) })
    return r.ok
  } catch {
    return false
  }
}

async function queryZoteroByDoi(doi) {
  const target = normDoi(doi)
  const url = `${zoteroBase}/api/users/0/items/top?q=${encodeURIComponent(doi)}&qmode=everything&limit=50`
  const r = await fetch(url, { signal: AbortSignal.timeout(10000) })
  if (!r.ok) throw new Error(`Zotero 查询失败: HTTP ${r.status}`)
  const arr = await r.json()

  const matches = []
  for (const item of arr) {
    const d = item.data || {}
    if (d.DOI && normDoi(d.DOI) === target) {
      matches.push({ key: item.key, kind: 'item', itemType: d.itemType || '', title: d.title || '', doi: d.DOI })
    } else if (d.itemType === 'attachment' && !d.parentItem && (d.url || '').toLowerCase().includes(target)) {
      matches.push({ key: item.key, kind: 'standalone_attachment', itemType: 'attachment', title: d.title || '', url: d.url || '' })
    }
  }

  let hasPdf = false
  for (const m of matches) {
    if (m.kind === 'standalone_attachment') {
      hasPdf = true
    } else {
      try {
        const cr = await fetch(`${zoteroBase}/api/users/0/items/${m.key}/children`, { signal: AbortSignal.timeout(8000) })
        if (cr.ok) {
          const children = await cr.json()
          if (children.some((c) => c.data && c.data.itemType === 'attachment' && c.data.contentType === 'application/pdf')) {
            hasPdf = true
          }
        }
      } catch {
        // 忽略子附件查询异常，不影响查重判定
      }
    }
  }

  return {
    exists: matches.length > 0,
    count: matches.length,
    keys: matches.map((m) => m.key),
    matches,
    has_pdf: hasPdf,
  }
}

async function importPdfToZotero(doi, pdfPath) {
  const pdfBuf = fs.readFileSync(pdfPath)
  const sessionID = crypto.randomUUID()
  const title = path.basename(pdfPath)
  const metaHeader = toAsciiJson({
    sessionID,
    url: `https://doi.org/${doi}`,
    title,
  })

  // 第 1 步：saveStandaloneAttachment
  const r1 = await fetch(`${zoteroBase}/connector/saveStandaloneAttachment`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/pdf',
      'Content-Length': String(pdfBuf.length),
      'X-Metadata': metaHeader,
    },
    body: pdfBuf,
    signal: AbortSignal.timeout(30000),
  })

  let uploadBody = null
  const r1Text = await r1.text()
  try {
    uploadBody = JSON.parse(r1Text)
  } catch {
    uploadBody = { raw: r1Text.slice(0, 200) }
  }

  if (![200, 201].includes(r1.status)) {
    return {
      attempted: true,
      session_id: sessionID,
      upload_status: r1.status,
      can_recognize: false,
      recognize_status: 0,
      recognized_title: '',
      recognized_type: '',
      error: `saveStandaloneAttachment HTTP ${r1.status}: ${r1Text.slice(0, 120)}`,
    }
  }

  // 第 2 步：getRecognizedItem（同 sessionID）
  const r2 = await fetch(`${zoteroBase}/connector/getRecognizedItem`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ sessionID }),
    signal: AbortSignal.timeout(60000),
  })

  let recJson = null
  if (r2.status === 200) {
    try {
      recJson = await r2.json()
    } catch {
      recJson = null
    }
  }

  return {
    attempted: true,
    session_id: sessionID,
    upload_status: r1.status,
    can_recognize: Boolean(uploadBody && uploadBody.canRecognize),
    recognize_status: r2.status,
    recognized_title: (recJson && recJson.title) || '',
    recognized_type: (recJson && recJson.itemType) || '',
    error: r2.status === 200 || r2.status === 204 ? '' : `getRecognizedItem HTTP ${r2.status}`,
  }
}

// ---------- OA 瀑布流：OpenAlex → Unpaywall → Europe PMC ----------
async function fetchOpenAlexBatch(dois) {
  const map = new Map()
  // OpenAlex 支持 | 批量过滤（一次最多约 50 个 DOI）
  for (let i = 0; i < dois.length; i += 25) {
    const slice = dois.slice(i, i + 25)
    const filter = slice.map((d) => `https://doi.org/${d}`).join('|')
    const url = `https://api.openalex.org/works?filter=doi:${encodeURIComponent(filter)}&per-page=50&mailto=${encodeURIComponent(mail)}`
    const res = await fetchJsonSmart(url, 20)
    if (res.ok && Array.isArray(res.data?.results)) {
      for (const w of res.data.results) {
        const d = normDoi(w.doi || w.ids?.doi || '')
        if (d) map.set(d, w)
      }
    }
    await sleep(250)
  }
  return map
}

function rankCandidate(c) {
  // 遵循 gemini-PDF获取-v1.md 排序：repository(VoR > AAM) > Europe PMC > publisher/journal(VoR) > repository(submittedVersion)
  if (c.hostType === 'repository' && c.version === 'publishedVersion') return 1
  if (c.hostType === 'repository' && c.version === 'acceptedVersion') return 2
  if (c.source === 'EuropePMC') return 3
  if (c.hostType === 'repository' && !c.version) return 4
  if (c.hostType !== 'repository' && c.version === 'publishedVersion') return 5
  if (c.hostType !== 'repository') return 6
  return 7 // submittedVersion 预印本兜底
}

async function probeOaWaterfall(doi, openAlexWork, needDownloadCandidates) {
  const candidates = []
  const seenUrl = new Set()
  const addCand = (cand) => {
    if (!cand.url || seenUrl.has(cand.url)) return
    seenUrl.add(cand.url)
    candidates.push(cand)
  }

  let isOa = false
  let oaStatus = 'closed'
  const sources = {}

  // 1) OpenAlex
  let oaWork = openAlexWork || null
  if (!oaWork) {
    const res = await fetchJsonSmart(
      `https://api.openalex.org/works/https://doi.org/${encodeURIComponent(doi)}?mailto=${encodeURIComponent(mail)}`,
      15,
    )
    if (res.ok) oaWork = res.data
    else sources.openalex = { error: res.error }
  }
  if (oaWork) {
    const oaFlag = Boolean(oaWork.open_access?.is_oa)
    const status = oaWork.open_access?.oa_status || (oaFlag ? 'oa' : 'closed')
    if (oaFlag) isOa = true
    if (status && status !== 'closed') oaStatus = status
    sources.openalex = { is_oa: oaFlag, oa_status: status, pmcid: oaWork.ids?.pmcid || '' }

    for (const loc of oaWork.locations || []) {
      if (loc.is_oa && loc.pdf_url) {
        addCand({
          source: 'OpenAlex',
          hostType: loc.source?.type === 'repository' ? 'repository' : 'publisher',
          repoName: loc.source?.display_name || '',
          version: loc.version || '',
          url: loc.pdf_url,
        })
      }
    }
    if (oaWork.best_oa_location?.pdf_url) {
      addCand({
        source: 'OpenAlex',
        hostType: oaWork.best_oa_location.source?.type === 'repository' ? 'repository' : 'publisher',
        repoName: oaWork.best_oa_location.source?.display_name || '',
        version: oaWork.best_oa_location.version || '',
        url: oaWork.best_oa_location.pdf_url,
      })
    }
  }

  // 2) Unpaywall
  const upw = await fetchJsonSmart(
    `https://api.unpaywall.org/v2/${encodeURIComponent(doi)}?email=${encodeURIComponent(mail)}`,
    15,
  )
  if (upw.ok && upw.data) {
    const u = upw.data
    if (u.is_oa) isOa = true
    if (u.oa_status && u.oa_status !== 'closed') oaStatus = u.oa_status
    sources.unpaywall = { is_oa: Boolean(u.is_oa), oa_status: u.oa_status || 'closed' }

    for (const loc of u.oa_locations || []) {
      if (loc.url_for_pdf) {
        addCand({
          source: 'Unpaywall',
          hostType: loc.host_type === 'repository' ? 'repository' : 'publisher',
          repoName: loc.repository_institution || '',
          version: loc.version || '',
          url: loc.url_for_pdf,
        })
      }
    }
  } else {
    sources.unpaywall = { error: upw.error || '查询失败' }
  }

  // 3) Europe PMC（需要实际下载时必查，以补全 PMC 仓储直链或 OA 状态）
  if (needDownloadCandidates) {
    const q = `DOI:"${doi}"`
    const epmc = await fetchJsonSmart(
      `https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=${encodeURIComponent(q)}&format=json&resultType=core`,
      8,
    )
    if (epmc.ok && epmc.data) {
      const hit = epmc.data.resultList?.result?.[0]
      if (hit) {
        const hitOa = hit.isOpenAccess === 'Y'
        if (hitOa) {
          isOa = true
          if (oaStatus === 'closed') oaStatus = 'green'
        }
        sources.europe_pmc = { hit: true, pmcid: hit.pmcid || '', is_oa: hitOa }
        for (const ft of hit.fullTextUrlList?.fullTextUrl || []) {
          if (ft.documentStyle === 'pdf' && ft.availabilityCode === 'OA' && ft.url) {
            addCand({
              source: 'EuropePMC',
              hostType: 'repository',
              repoName: 'Europe PMC',
              version: 'publishedVersion',
              url: ft.url,
            })
          }
        }
        if (hit.pmcid && hitOa) {
          addCand({
            source: 'EuropePMC',
            hostType: 'repository',
            repoName: 'Europe PMC Render',
            version: 'publishedVersion',
            url: `https://europepmc.org/backend/ptpmcrender.fcgi?accid=${encodeURIComponent(hit.pmcid)}&blobtype=pdf`,
          })
        }
      } else {
        sources.europe_pmc = { hit: false }
      }
    } else {
      sources.europe_pmc = { error: epmc.error || '查询失败' }
    }
  } else {
    sources.europe_pmc = { skipped: '已在库，跳过下载探测' }
  }

  candidates.sort((a, b) => rankCandidate(a) - rankCandidate(b))
  return { isOa, oaStatus, sources, candidates }
}

// ---------- 主流程 ----------
async function main() {
  const startedAt = new Date().toISOString()
  const items = parseMarkdownList(listPath)
  if (!items.length) {
    console.error(`清单中未解析到任何 DOI：${listPath}`)
    process.exit(2)
  }

  const alive = await checkZoteroAlive()
  if (!alive) {
    console.error(`Zotero 本地服务不可用：${zoteroBase}/connector/ping`)
    process.exit(3)
  }

  console.log(`清单：${listPath}（共 ${items.length} 篇）｜Zotero：${zoteroBase}｜输出：${outDir}`)
  const oaBatchMap = await fetchOpenAlexBatch(items.map((x) => x.doi))

  const results = []
  let importedCount = 0

  for (const paper of items) {
    const preZot = await queryZoteroByDoi(paper.doi)
    const oaInfo = await probeOaWaterfall(paper.doi, oaBatchMap.get(normDoi(paper.doi)), !preZot.exists)

    const row = {
      index: paper.index,
      doi: paper.doi,
      title: paper.title,
      authors: paper.authors,
      year: paper.year,
      journal: paper.journal,
      oa: oaInfo.isOa,
      oa_status: oaInfo.oaStatus,
      oa_sources: oaInfo.sources,
      candidate_count: oaInfo.candidates.length,
      pre_zotero: {
        exists: preZot.exists,
        count: preZot.count,
        keys: preZot.keys,
        has_pdf: preZot.has_pdf,
      },
      download: {
        ok: false,
        source: '',
        url: '',
        file: '',
        bytes: 0,
        sha16: '',
        pdf_header: '',
        error: '',
      },
      zotero_import: {
        attempted: false,
        session_id: '',
        upload_status: 0,
        can_recognize: false,
        recognize_status: 0,
        recognized_title: '',
        recognized_type: '',
        error: '',
      },
      post_zotero: {
        exists: preZot.exists,
        count: preZot.count,
        keys: preZot.keys,
      },
      status: '',
      note: '',
    }

    if (preZot.exists) {
      row.status = '已存在'
      const kinds = preZot.matches.map((m) => (m.kind === 'standalone_attachment' ? `${m.key}(顶层PDF)` : `${m.key}(${m.itemType})`))
      row.note = `导入前查重命中：${kinds.join(', ')}${preZot.has_pdf ? '，含PDF' : '，无PDF附件'}，跳过`
    } else if (!oaInfo.isOa && oaInfo.candidates.length === 0) {
      row.status = '无 OA'
      row.note = 'OpenAlex/Unpaywall 均判定闭源付费墙（closed），合法跳过'
    } else if (importedCount >= downloadLimit) {
      row.status = '跳过(达上限)'
      row.note = `已达 --只下 ${downloadLimit} 上限，未执行下载与入库`
    } else if (oaInfo.candidates.length === 0) {
      row.status = '下载失败'
      row.download.error = '元数据标 OA 但无可用 PDF 候选链接'
      row.note = row.download.error
    } else {
      // 依次尝试排序后的合法 OA PDF 候选
      const destFile = path.join(pdfDir, safeFileNameFromDoi(paper.doi))
      const attemptErrors = []
      let downloaded = null

      for (const cand of oaInfo.candidates) {
        const dl = await downloadFileSmart(cand.url, destFile, 45)
        if (dl.ok) {
          downloaded = { cand, dl }
          break
        }
        attemptErrors.push(`[${cand.source}/${cand.hostType}] ${dl.error}`)
        await sleep(300)
      }

      if (!downloaded) {
        row.status = '下载失败'
        row.download.error = attemptErrors.join('；')
        row.note = `OA(${oaInfo.oaStatus}) 但脚本下载失败：${row.download.error}`
      } else {
        const buf = fs.readFileSync(destFile)
        row.download = {
          ok: true,
          source: `${downloaded.cand.source}:${downloaded.cand.repoName || downloaded.cand.hostType}`,
          url: downloaded.cand.url,
          file: path.relative(process.cwd(), destFile).replace(/\\/g, '/'),
          bytes: buf.length,
          sha16: sha16OfBuffer(buf),
          pdf_header: downloaded.dl.pdfHeader,
          error: '',
        }

        // 导入 Zotero + 等待识别
        const imp = await importPdfToZotero(paper.doi, destFile)
        row.zotero_import = imp
        importedCount += 1

        // 稍等索引刷盘后做导入后查重
        await sleep(1500)
        const postZot = await queryZoteroByDoi(paper.doi)
        row.post_zotero = {
          exists: postZot.exists,
          count: postZot.count,
          keys: postZot.keys,
        }

        if (imp.recognize_status === 200) {
          row.status = '成功'
          row.note = `下载 ${buf.length} B (%PDF-)，识别 200 (${imp.recognized_type})，入库后查重 ${postZot.count} 条 [${postZot.keys.join(',')}]`
        } else if (imp.recognize_status === 204) {
          row.status = '识别失败(204)'
          row.note = `下载 ${buf.length} B (%PDF-)，识别 204（顶层 PDF 已留库），入库后查重 ${postZot.count} 条 [${postZot.keys.join(',')}]`
        } else {
          row.status = '下载失败'
          row.note = `PDF 已下载(${buf.length} B)，但 Zotero 导入异常：${imp.error}`
        }
      }
    }

    results.push(row)
    const tag = `[${String(row.index).padStart(2, '0')}/${items.length}]`
    console.log(`${tag} ${row.status.padEnd(8)} | ${row.doi} | OA=${row.oa ? row.oa_status : 'closed'} | ${row.note}`)
    await sleep(300)
  }

  const counts = {}
  for (const r of results) counts[r.status] = (counts[r.status] || 0) + 1

  const outputObj = {
    generated_at: new Date().toISOString(),
    started_at: startedAt,
    list_file: listPath,
    zotero_base: zoteroBase,
    total: results.length,
    summary: counts,
    items: results,
  }

  const statusJsonPath = path.join(outDir, '状态表.json')
  fs.writeFileSync(statusJsonPath, JSON.stringify(outputObj, null, 2) + '\n', 'utf8')

  console.log('\n=== 汇总 ===')
  console.log(JSON.stringify({ total: results.length, ...counts }))
  console.log(`状态表已写入：${statusJsonPath}`)
  process.exit(0)
}

main().catch((err) => {
  console.error('致命错误：', err)
  process.exit(1)
})
