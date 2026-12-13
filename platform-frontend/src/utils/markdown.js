/**
 * Markdown + KaTeX 数学公式 + DOMPurify XSS 防护统一渲染工具。
 * 支持块级公式 ($$...$$ / \[...\]) 与行内公式 ($...$ / \(...\))，适用于高校理工科课程 AI 助教解答渲染。
 */
import DOMPurify from 'dompurify'
import katex from 'katex'
import 'katex/dist/katex.min.css'
import { marked } from 'marked'

marked.setOptions({
  gfm: true,
  breaks: true,
})

function renderKatexSafe(tex, displayMode) {
  try {
    return katex.renderToString(tex.trim(), {
      displayMode,
      throwOnError: false,
      strict: false,
    })
  } catch {
    return tex
  }
}

export function renderMarkdownWithMath(rawText) {
  if (!rawText) return ''
  const uid = Math.random().toString(36).slice(2, 10)
  const mathTokens = []
  const stash = (tex, displayMode) => {
    const idx = mathTokens.length
    mathTokens.push(renderKatexSafe(tex, displayMode))
    return `@@KATEX_${uid}_${idx}@@`
  }

  // 先保护围栏代码块与行内代码片段，避免代码里的 $ 或占位符被误处理
  const codeTokens = []
  let text = String(rawText).replace(/```[\s\S]*?```|~~~[\s\S]*?~~~|(`+)(?:(?!\1)[^\n])+\1/g, (match) => {
    const idx = codeTokens.length
    codeTokens.push(match)
    return `@@CODE_${uid}_${idx}@@`
  })

  // 1. 块级公式 $$...$$ 与 \[...\]
  text = text.replace(/\$\$([\s\S]+?)\$\$/g, (_, tex) => stash(tex, true))
  text = text.replace(/\\\[([\s\S]+?)\\\]/g, (_, tex) => stash(tex, true))
  // 2. 行内公式 $...$ 与 \(...\)（收紧规则避免 $10 到 $20、$100 and $200 等货币价格误触发 KaTeX）
  text = text.replace(
    /(?<![\\$])\$(?!\$)(?!\s)([^$\n]*?)(?<!\s)(?<!\\)\$(?!\$)(?!\d)/g,
    (match, tex) => {
      if (!tex.trim()) return match
      if (/^\d/.test(tex) && /[\u4e00-\u9fff]/.test(tex) && !/[\\^_=<>+*/]/.test(tex)) {
        return match
      }
      return stash(tex, false)
    }
  )
  text = text.replace(/\\\((.+?)\\\)/g, (_, tex) => stash(tex, false))

  // 恢复代码块后交由 marked 转 HTML
  const codeRe = new RegExp(`@@CODE_${uid}_(\\d+)@@`, 'g')
  text = text.replace(codeRe, (_, idx) => codeTokens[Number(idx)] ?? '')
  let html = marked.parse(text)

  // 恢复 KaTeX HTML 并用 DOMPurify 清理潜在 XSS
  const katexRe = new RegExp(`@@KATEX_${uid}_(\\d+)@@`, 'g')
  html = html.replace(katexRe, (_, idx) => mathTokens[Number(idx)] ?? '')
  return DOMPurify.sanitize(html, {
    ADD_TAGS: ['math', 'semantics', 'mrow', 'mi', 'mo', 'mn', 'msup', 'msub', 'mfrac', 'msqrt', 'annotation'],
    ADD_ATTR: ['style', 'aria-hidden', 'encoding', 'xmlns'],
  })
}
