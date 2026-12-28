import { satteri, satteriHeadingIdsPlugin } from '@astrojs/markdown-satteri'
import starlight from '@astrojs/starlight'
import { defineConfig } from 'astro/config'
import { copyFileSync } from 'node:fs'

const base = '/kora'
const repository = 'https://github.com/realkarych/kora'

copyFileSync(
  new URL('../web/public/IBM-Plex-OFL.txt', import.meta.url),
  new URL('public/IBM-Plex-OFL.txt', import.meta.url)
)
copyFileSync(
  new URL('../web/src/brand/favicon.svg', import.meta.url),
  new URL('public/favicon.svg', import.meta.url)
)

copyFileSync(
  new URL('../examples/ci-decision/graph.py', import.meta.url),
  new URL('public/graph.py', import.meta.url)
)

function keepTogether(text) {
  return text
    .replace(/(\d) (?=[KMG]iB\b|[КМГ]иБ|bytes?\b|байт|\d{3}(?!\d))/g, '$1\u00a0')
    .replace(/(\d) (?=(?:second|minute|hour|day|token|pixel)s?\b|секунд|минут|час|дней|токен|пиксел)/g, '$1\u00a0')
    .replace(/(?<![\p{L}\p{N}_])([авикосу]) (?=\p{L})/giu, '$1\u00a0')
}

const guideMarkup = {
  name: 'guide-markup',
  table(node, context) {
    const [head, ...rows] = node.children
    const labels = head.children.map(cell => keepTogether(context.textContent(cell)))
    for (const row of rows) {
      row.children.forEach((cell, index) => {
        context.setField(cell, 'data', { hProperties: { 'data-column': labels[index] } })
      })
    }
  },
  link(node, context) {
    const match = /^\.\/([a-z-]+)\.md(#.*)?$/.exec(node.url)
    if (!match) return
    const [, target, fragment = ''] = match
    const parent = context.fileURL.pathname.endsWith('/index.md') ? './' : '../'
    const route = target === 'index' ? '' : target + '/'
    context.setField(node, 'url', parent + route + fragment)
  },
  image(node, context) {
    const match = /\/public\/screens\/([a-z-]+)-light\.png$/.exec(node.url)
    if (!match) return
    context.replaceNode(node, ['light', 'dark'].map(theme => {
      const url = base + '/screens/' + match[1] + '-' + theme + '.png'
      return {
        type: 'link',
        url,
        data: { hProperties: { className: ['screen', theme] } },
        children: [{ ...node, url }],
      }
    }))
  },
}

const prose = new Set(['p', 'li', 'a', 'em', 'strong', 'th', 'td', 'h2', 'h3'])

const typography = {
  name: 'guide-typography',
  text(node, context) {
    if (!prose.has(context.parent(node)?.tagName)) return
    const value = keepTogether(node.value)
    if (value !== node.value) context.setField(node, 'value', value)
  },
  element: {
    filter: ['h2', 'h3'],
    visit(node, context) {
      const id = node.properties.id
      const legacy = id.replace(/(^|-)([авикосу])-(?=\p{Script=Cyrillic})/gu, '$1$2')
      if (legacy === id) return
      const alias = { type: 'element', tagName: 'span', properties: { id: legacy }, children: [] }
      context.setField(node, 'children', [alias, ...node.children])
    },
  },
}

const shortInlineCode = 20
const maxUnbrokenWord = 26
const hexId = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/i
const breakPoint = () => ({ type: 'element', tagName: 'wbr', properties: {}, children: [] })

function unit(token) {
  return { type: 'element', tagName: 'span', properties: { className: ['unit'] }, children: [token] }
}

function splitWord(word) {
  if (word.length <= maxUnbrokenWord && !word.includes('/')) return [word]
  if (hexId.test(word)) return word.match(/.{8}/g)
  return word.split(/(?<=[/=|,(])(?=[^/)])|(?<=[a-z_)]\.)(?=[a-z])/i)
}

function codeParts(text) {
  const children = []
  for (const word of text.split(/(\s+)/)) {
    for (const [index, value] of splitWord(word).entries()) {
      if (index) children.push(breakPoint())
      const token = { type: 'text', value }
      if (value) children.push(value.trim() ? unit(token) : token)
    }
  }
  return children
}

const inlineCode = {
  name: 'inline-code',
  element: {
    filter: ['code'],
    visit(node, context) {
      if (context.parent(node)?.tagName === 'pre') return
      const [text] = node.children
      if (node.children.length !== 1 || text.type !== 'text') return
      if (/^\w+$/.test(text.value) && !hexId.test(text.value)) return
      const parts = text.value.length <= shortInlineCode ? [unit(text)] : codeParts(text.value)
      context.setField(node, 'children', parts)
    },
  },
}

function wrapCommands(element) {
  element.children = element.children.flatMap(child => {
    if (child.type === 'element') wrapCommands(child)
    if (child.type !== 'text') return [child]
    const parts = /[-/]/.test(child.value) || child.value.length > maxUnbrokenWord
      ? codeParts(child.value)
      : [child]
    if (/[=(,.]$/.test(child.value)) parts.push(breakPoint())
    return parts
  })
}

const commandLines = {
  name: 'command-lines',
  hooks: {
    postprocessRenderedLine({ renderData }) {
      wrapCommands(renderData.lineAst)
    },
  },
}

export default defineConfig({
  site: 'https://realkarych.github.io',
  base,
  trailingSlash: 'always',
  markdown: {
    processor: satteri({
      mdastPlugins: [guideMarkup],
      hastPlugins: [satteriHeadingIdsPlugin(), typography, inlineCode],
    }),
  },
  integrations: [
    starlight({
      title: { en: 'Kora Docs', ru: 'Kora · Документация' },
      logo: {
        light: '../web/src/brand/kora.svg',
        dark: '../web/src/brand/kora-dark.svg',
        alt: 'Kora',
        replacesTitle: true,
      },
      locales: {
        root: { label: 'English', lang: 'en' },
        ru: { label: 'Русский' },
      },
      social: [{ icon: 'github', label: 'GitHub', href: repository }],
      editLink: { baseUrl: repository + '/edit/master/docs/' },
      components: {
        Hero: './src/components/Intro.astro',
        TableOfContents: './src/components/Outline.astro',
        LanguageSelect: './src/components/Language.astro',
        Search: './src/components/Search.astro',
      },
      expressiveCode: {
        styleOverrides: { borderRadius: '0.625rem', codeLineHeight: '1.6' },
        defaultProps: { wrap: true },
        plugins: [commandLines],
      },
      customCss: ['./src/styles/docs.css'],
      sidebar: [
        {
          label: 'Get started',
          translations: { ru: 'Начало работы' },
          items: ['index', 'install', 'concepts'],
        },
        {
          label: 'CI tutorial',
          translations: { ru: 'Учебник по CI' },
          items: ['ci-tutorial', 'ci-run', 'ci-check', 'ci-improve'],
        },
        {
          label: 'Your project',
          translations: { ru: 'Своя задача' },
          items: ['coding', 'first-graph', 'graphs', 'examples'],
        },
        {
          label: 'Runs and results',
          translations: { ru: 'Запуски и результаты' },
          items: ['runs', 'console', 'troubleshoot'],
        },
        {
          label: 'Improve & Team',
          translations: { ru: 'Улучшение и команда' },
          items: [
            'improve', 'compare', 'releases',
            { slug: 'team', label: 'Join a team', translations: { ru: 'Войти в команду' } },
            { slug: 'team-setup', label: 'Set up a server', translations: { ru: 'Развернуть сервер' } },
          ],
        },
        {
          label: 'Automation',
          translations: { ru: 'Автоматизация' },
          collapsed: true,
          items: ['automation', 'webhooks'],
        },
        {
          label: 'Reference',
          translations: { ru: 'Справочник' },
          collapsed: true,
          items: ['cli', 'dsl', 'schemas', 'nodes', 'data-flow', 'retries', 'extensions', 'integrations', 'settings'],
        },
      ],
    }),
  ],
})
