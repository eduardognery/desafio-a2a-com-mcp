"""Servidor de salas MCP stateless sobre HTTP Streamable.

O wire handler permanece pequeno e explícito para validar os metadados por
request antes de despachar; os contratos MCP são os da revisão 2026-07-28.
"""
from __future__ import annotations

import base64, hashlib, hmac, json, os, secrets, sys, time
from datetime import datetime, time as day_time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse
try:
    from mcp.types import Tool as MCPTool
except ImportError:  # permite diagnóstico local sem instalar requirements.txt
    MCPTool = None

ROOT = Path(__file__).resolve().parents[1]
ROOMS = json.loads((ROOT / "dados/salas.json").read_text(encoding="utf-8"))
RESERVATIONS = json.loads((ROOT / "dados/reservas.json").read_text(encoding="utf-8"))
POLICY = (ROOT / "dados/politica-de-uso.md").read_text(encoding="utf-8")
POLICY_VERSION = POLICY.splitlines()[0].split(":", 1)[1].strip()
SECRET = os.environ.get("REQUEST_STATE_SECRET", "").encode()
if len(SECRET) < 32:
    raise RuntimeError("REQUEST_STATE_SECRET deve conter ao menos 32 bytes aleatorios")
ROOM_BY_ID = {r["id"]: r for r in ROOMS}


def token(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    body = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(hmac.new(SECRET, body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
    return "v1." + body + "." + sig


def untoken(value: str) -> dict:
    try:
        prefix, body, signature = value.split(".", 2)
        expected = base64.urlsafe_b64encode(hmac.new(SECRET, body.encode(), hashlib.sha256).digest()).decode().rstrip("=")
        if prefix != "v1" or not hmac.compare_digest(signature, expected):
            raise ValueError
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if payload["exp"] < time.time():
            raise ValueError
        return payload
    except Exception as exc:
        raise ValueError("Invalid or expired requestState") from exc


def dt(value: str) -> datetime:
    return datetime.fromisoformat(value)


def validate(args: dict) -> str | None:
    room_id = args.get("sala", "")
    if room_id not in ROOM_BY_ID:
        return f"Sala inexistente: {room_id}"
    try:
        start, end = dt(args["inicio"]), dt(args["fim"])
    except Exception:
        return "Intervalo invalido: fim deve ser posterior a inicio"
    if end <= start:
        return "Intervalo invalido: fim deve ser posterior a inicio"
    if start.time().replace(tzinfo=None) < day_time(8) or start.time().replace(tzinfo=None) >= day_time(20) or end.time().replace(tzinfo=None) > day_time(20) or (end.date() != start.date()):
        return "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
    if (end - start).total_seconds() > 7200:
        return "Duracao acima do limite: a politica permite no maximo 2 horas"
    return None


def conflicts(room: str, start: datetime, end: datetime) -> list[dict]:
    return [r for r in RESERVATIONS if r["sala"] == room and dt(r["inicio"]) < end and dt(r["fim"]) > start]


def alternatives(args: dict) -> list[str]:
    requested = ROOM_BY_ID[args["sala"]]
    start, end = dt(args["inicio"]), dt(args["fim"])
    choices = [r for r in ROOMS if r["id"] != requested["id"] and r["capacidade"] >= requested["capacidade"] and not conflicts(r["id"], start, end)]
    choices.sort(key=lambda r: (r["capacidade"], r["id"]))
    return [r["id"] for r in choices[:3]]


def result(data: dict, is_error: bool = False) -> dict:
    return {"resultType": "complete", "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "structuredContent": data, **({"isError": True} if is_error else {})}


TOOLS = [
 {"name":"listar_salas","description":"Lista as salas de reuniao.","inputSchema":{"type":"object","properties":{},"additionalProperties":False},"outputSchema":{"type":"object","properties":{"salas":{"type":"array","items":{"type":"object"}}},"required":["salas"]}},
 {"name":"consultar_disponibilidade","description":"Consulta disponibilidade de uma sala.","inputSchema":{"type":"object","properties":{"sala":{"type":"string"},"inicio":{"type":"string"},"fim":{"type":"string"}},"required":["sala","inicio","fim"]}},
 {"name":"reservar_sala","description":"Reserva uma sala de reuniao.","inputSchema":{"type":"object","properties":{"sala":{"type":"string"},"inicio":{"type":"string"},"fim":{"type":"string"},"responsavel":{"type":"string"}},"required":["sala","inicio","fim","responsavel"]}},
]
if MCPTool is not None:
    # Validar os schemas de entrada/saída com os tipos oficiais do SDK MCP v2.
    TOOLS = [MCPTool.model_validate(tool).model_dump(by_alias=True, exclude_none=True) for tool in TOOLS]


def dispatch(method: str, params: dict, headers) -> tuple[dict, int]:
    meta = params.get("_meta") or {}
    if "io.modelcontextprotocol/protocolVersion" not in meta or "io.modelcontextprotocol/clientCapabilities" not in meta:
        return {"code":-32602,"message":"_meta requires protocolVersion and clientCapabilities"}, 400
    if method == "tools/list":
        return {"tools":TOOLS}, 200
    if method == "resources/read":
        uri = params.get("uri")
        if uri != "politica://uso": return {"code":-32602,"message":"Resource not found"}, 400
        return {"contents":[{"uri":uri,"mimeType":"text/markdown","text":POLICY}]}, 200
    if method != "tools/call": return {"code":-32601,"message":"Method not found"}, 400
    name, args = params.get("name"), params.get("arguments") or {}
    if name not in {t["name"] for t in TOOLS}: return {"code":-32602,"message":"Unknown tool"}, 400
    if name == "listar_salas": return result({"salas":ROOMS}), 200
    error = validate(args)
    if error: return result({"error":error}, True), 200
    start, end = dt(args["inicio"]), dt(args["fim"])
    busy = conflicts(args["sala"], start, end)
    if name == "consultar_disponibilidade":
        return result({"sala":args["sala"],"inicio":args["inicio"],"fim":args["fim"],"disponivel":not busy,"conflitos":busy}), 200
    request_state = params.get("requestState")
    responses = params.get("inputResponses") or {}
    if request_state:
        try: sealed = untoken(request_state)
        except ValueError as exc: return {"code":-32602,"message":str(exc)}, 400
        if sealed.get("tool") != "reservar_sala": return {"code":-32602,"message":"requestState belongs to another tool"}, 400
        original = sealed["args"]
        response = next(iter(responses.values()), {})
        if response.get("action") in ("decline", "cancel"):
            return result({"reservado":False,"motivo":"Reserva recusada pelo usuario."}), 200
        chosen = (response.get("content") or {}).get("sala")
        if chosen not in sealed["choices"]: return {"code":-32602,"message":"Invalid input response"}, 400
        args = dict(original, sala=chosen)
    elif busy:
        choices = alternatives(args)
        if not choices: return result({"error":"Sem alternativas disponiveis no intervalo"}, True), 200
        caps = meta.get("io.modelcontextprotocol/clientCapabilities", {})
        if not (caps.get("elicitation", {}).get("form") is not None):
            return {"code":-32021,"message":"Client lacks required capabilities","data":{"requiredCapabilities":["elicitation.form"]}}, 400
        key = "__main__:escolha_de_sala"
        return {"resultType":"input_required","inputRequests":{key:{"method":"elicitation/create","params":{"mode":"form","message":"A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.","requestedSchema":{"type":"object","properties":{"sala":{"type":"string","enum":choices}},"required":["sala"]}}}},"requestState":token({"exp":time.time()+900,"tool":"reservar_sala","args":args,"choices":choices})}, 200
    if name == "reservar_sala":
        if conflicts(args["sala"], dt(args["inicio"]), dt(args["fim"])):
            return result({"error":"Sem alternativas disponiveis no intervalo"}, True), 200
        row = {"id":f"res-{len(RESERVATIONS)+1:04d}", **args}
        RESERVATIONS.append(row)
        data = {"reserva":row["id"],"reservado":True,**args,"politica":POLICY_VERSION}
        return result(data), 200
    return {"code":-32602,"message":"Invalid params"}, 400


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/mcp": self.send_error(404); return
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            method, ident = req.get("method"), req.get("id")
            meta = (req.get("params") or {}).get("_meta") or {}
            print(json.dumps({"method":method,"id":ident,"traceparent":meta.get("traceparent")}), file=sys.stderr, flush=True)
            expected_name = (req.get("params") or {}).get("name") if method == "tools/call" else (req.get("params") or {}).get("uri") if method == "resources/read" else None
            missing_meta = "io.modelcontextprotocol/protocolVersion" not in meta or "io.modelcontextprotocol/clientCapabilities" not in meta
            mismatch = (self.headers.get("Mcp-Method") != method or self.headers.get("MCP-Protocol-Version") != meta.get("io.modelcontextprotocol/protocolVersion") or (expected_name is not None and self.headers.get("Mcp-Name") != expected_name))
            if missing_meta:
                value, status = {"code":-32602,"message":"_meta requires protocolVersion and clientCapabilities"}, 400
            elif mismatch:
                value, status = {"code":-32020,"message":"MCP headers do not match request body"}, 400
            else:
                value, status = dispatch(method, req.get("params") or {}, self.headers)
            if "code" in value:
                body = {"jsonrpc":"2.0","id":ident,"error":{"code":value["code"],"message":value["message"],**({"data":value["data"]} if "data" in value else {})}}
            else: body = {"jsonrpc":"2.0","id":ident,"result":value}
            raw=json.dumps(body,ensure_ascii=False).encode(); self.send_response(status); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw)
        except Exception as exc:
            raw=json.dumps({"jsonrpc":"2.0","id":None,"error":{"code":-32603,"message":str(exc)}}).encode(); self.send_response(500); self.send_header("Content-Type","application/json"); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def log_message(self, *_): pass


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", int(os.getenv("MCP_PORT", "7301"))), Handler).serve_forever()
