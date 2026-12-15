import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
// Self-hosted (SPEC design pass): bundled by Vite, no network needed at runtime, unlike a
// Google Fonts <link>.
import '@fontsource/ibm-plex-sans-hebrew/400.css'
import '@fontsource/ibm-plex-sans-hebrew/500.css'
import '@fontsource/ibm-plex-sans-hebrew/600.css'
import '@fontsource/ibm-plex-sans-hebrew/700.css'
import './index.css'
import App from './App.tsx'
import SplashScreen from './SplashScreen.tsx'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <App />
    <SplashScreen />
  </StrictMode>,
)
