import os
import psycopg2
from fastapi import FastAPI
from prometheus_fastapi_instrumentator import Instrumentator

app = FastAPI(title="Docker Zones Demo API")
Instrumentator().instrument(app).expose(app)

@app.get("/")
def root():
    return {"status": "ok", "service": "fastapi", "zone": "app_zone"}

@app.get("/health")
def health():
    return {"status": "healthy"}

@app.get("/db-check")
def db_check():
    try:
        conn = psycopg2.connect(
            host=os.getenv("DB_HOST"),
            dbname=os.getenv("DB_NAME"),
            user=os.getenv("DB_USER"),
            password=os.getenv("DB_PASSWORD"),
            connect_timeout=2,
        )
        cur = conn.cursor()
        cur.execute("SELECT NOW();")
        server_time = str(cur.fetchone()[0])
        cur.close()
        conn.close()
        return {"db_status": "connected", "server_time": server_time}
    except Exception as e:
        return {"db_status": "blocked_or_unreachable", "detail": str(e).strip()}
