import '@fontsource/inter/latin-400.css'
import '@fontsource/inter/cyrillic-400.css'
import '@fontsource/inter/latin-500.css'
import '@fontsource/inter/cyrillic-500.css'
import '@fontsource/inter/latin-600.css'
import '@fontsource/inter/cyrillic-600.css'
import '@fontsource/inter/latin-700.css'
import '@fontsource/inter/cyrillic-700.css'
import '@fontsource/ibm-plex-mono/latin-400.css'
import '@fontsource/ibm-plex-mono/cyrillic-400.css'
import { createRoot } from 'react-dom/client'
import { App } from './app/App'
import { Provider } from '@gravity-ui/uikit'
import './app/layout.css'
import './app/style.css'
import '@gravity-ui/uikit/styles/styles.css'
import './app/gravity.css'
import './app/mobile.css'
import './app/motion.css'
createRoot(document.getElementById('root')!).render(
  <Provider theme="light" lang="ru">
    <App />
  </Provider>,
)
