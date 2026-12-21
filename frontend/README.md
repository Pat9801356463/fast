# Frontend

React (Vite) app for the agency dashboard: Dashboard, Customers, Calls (transcript, verdict override, audit trail), Work queue.
It calls the existing API through a dev proxy (`/api/*` -> the FastAPI backend), so no CORS setup is needed.

Run with Docker (from the repo root):    docker compose -f docker-compose.yml -f docker-compose.frontend.yml up -d
Then open port 5173 and sign in with your SERVICE_TOKEN and your name.

Run without Docker:                       cd frontend && npm install && npm run dev      (API_URL=http://localhost:8000 by default)

Notes: the token is kept in sessionStorage (this tab only). The dev server is for development and demos; for production run
`npm run build` and serve `frontend/dist` behind a reverse proxy that forwards `/api` to the backend and adds real authentication.
The older single-file page at /dashboard on the API keeps working.
