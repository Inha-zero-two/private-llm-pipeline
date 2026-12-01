import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from '@/App.tsx'
import Monitor from '@/monitor/Monitor.tsx'

const page = window.location.pathname.replace(/\/$/, '')

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    {page === '/monitor' ? <Monitor /> : <App presentation={page === '/presentation'} />}
  </StrictMode>,
)
