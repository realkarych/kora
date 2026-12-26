import { satteri } from '@astrojs/markdown-satteri'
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

const guideMarkup = {
  name: 'guide-markup',
  table(node, context) {
    const [head, ...rows] = node.children
    const labels = head.children.map(cell => context.textContent(cell))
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

export default defineConfig({
  site: 'https://realkarych.github.io',
  base,
  trailingSlash: 'always',
  markdown: { processor: satteri({ mdastPlugins: [guideMarkup] }) },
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
        LanguageSelect: './src/components/Language.astro',
        Search: './src/components/Search.astro',
      },
      expressiveCode: {
        styleOverrides: { borderRadius: '0.625rem', codeLineHeight: '1.6' },
        defaultProps: { wrap: true },
      },
      customCss: ['./src/styles/docs.css'],
      sidebar: [
        {
          label: 'Get started',
          translations: { ru: 'Начало работы' },
          items: ['index', 'install', 'first-graph', 'console', 'concepts'],
        },
        {
          label: 'Guides',
          translations: { ru: 'Руководства' },
          items: ['graphs', 'examples', 'runs', 'releases', 'compare', 'automation', 'webhooks'],
        },
        {
          label: 'Graph language',
          translations: { ru: 'Язык графов' },
          items: ['dsl', 'schemas', 'nodes', 'data-flow', 'retries'],
        },
        {
          label: 'Team',
          translations: { ru: 'Командная работа' },
          items: ['team', 'team-setup'],
        },
        {
          label: 'Reference',
          translations: { ru: 'Справочник' },
          items: ['cli', 'settings', 'integrations', 'troubleshoot'],
        },
      ],
    }),
  ],
})
