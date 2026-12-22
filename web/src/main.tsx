import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import favicon from './brand/favicon.svg?inline'
import './index.css'
import App from './App'
import './console.css'

const root = document.getElementById('root')

if (root === null) {
  throw new Error('The kora page is missing its root element.')
}

const icon = document.createElement('link')
icon.rel = 'icon'
icon.href = favicon
document.querySelector('link[rel="icon"]')?.replaceWith(icon)

createRoot(root).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
