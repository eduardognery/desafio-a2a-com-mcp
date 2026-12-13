from __future__ import annotations
import json, os, re, secrets, threading, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MCP_URL=os.getenv("MCP_URL","http://127.0.0.1:7301/mcp")
PORT=int(os.getenv("AGENT_PORT","7300"))
TASKS: dict[str,dict]={}
LOCK=threading.RLock()
COUNTER=0
CARD={"name":"Central de Salas","description":"Reserva salas de reuniao da Hill Valley Tech.","provider":{"organization":"Hill Valley Tech","url":"https://hillvalley.example"},"version":"1.0.0","supportedInterfaces":[{"url":os.getenv("AGENT_URL",f"http://127.0.0.1:{PORT}")+"/a2a","protocolBinding":"JSONRPC","protocolVersion":"1.0"}],"capabilities":{"streaming":False,"pushNotifications":False,"extendedAgentCard":False},"defaultInputModes":["text/plain"],"defaultOutputModes":["text/plain"],"skills":[{"id":"reservar-sala","name":"Reservar sala","description":"Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.","tags":["salas","agenda"],"inputModes":["text/plain"],"outputModes":["text/plain"],"examples":["reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"]}]}

def rpc(method,params,trace=None):
    global COUNTER
    with LOCK: COUNTER+=1; ident=COUNTER
    headers={"Content-Type":"application/json","Accept":"application/json, text/event-stream","MCP-Protocol-Version":"2026-07-28","Mcp-Method":method}
    bodyparams=dict(params)
    bodyparams["_meta"]={"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{"elicitation":{"form":{}}}}
    if trace:
        parts=trace.split("-")
        bodyparams["_meta"]["traceparent"]="00-"+parts[1]+"-"+secrets.token_hex(8)+"-01" if len(parts)==4 else trace
    if method=="tools/call": headers["Mcp-Name"]=params["name"]
    if method=="resources/read": headers["Mcp-Name"]=params["uri"]
    req=urllib.request.Request(MCP_URL,data=json.dumps({"jsonrpc":"2.0","id":ident,"method":method,"params":bodyparams}).encode(),headers=headers,method="POST")
    try:
        with urllib.request.urlopen(req,timeout=15) as res: out=json.loads(res.read())
    except urllib.error.HTTPError as exc: out=json.loads(exc.read())
    if "error" in out: return {"error":out["error"]}
    return out.get("result",{})

def get_text(message):
    return " ".join(p.get("text","") for p in message.get("parts",[]) if isinstance(p,dict))

def msg(role,text,task):
    m={"messageId":"msg-"+secrets.token_hex(6),"role":role,"parts":[{"text":text}],"taskId":task["id"],"contextId":task["contextId"]}
    task["history"].append(m); task["status"]={"state":task["state"],"message":m}

def task_wire(t):
    return {"id":t["id"],"contextId":t["contextId"],"status":t["status"],"history":t["history"],"artifacts":t["artifacts"]}

def artifact(task,data):
    task["artifacts"]=[{"artifactId":"art-"+secrets.token_hex(6),"name":"reserva","parts":[{"text":json.dumps(data,ensure_ascii=False)}]}]
    task["state"]="TASK_STATE_COMPLETED"; msg("ROLE_AGENT",f"Reserva {data['reserva']} confirmada na {data['sala']}.",task)

def fail(task,text):
    task["state"]="TASK_STATE_FAILED"; msg("ROLE_AGENT",text,task)

def start_booking(task,text,trace):
    match=re.fullmatch(r"reservar sala=(\S+) inicio=(\S+) fim=(\S+) responsavel=(.+)",text)
    if not match: task["state"]="TASK_STATE_FAILED"; msg("ROLE_AGENT","Formato invalido. Use: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>",task); return
    args=dict(zip(("sala","inicio","fim","responsavel"),match.groups()))
    # MCP host discovery precedes the first call; policy version is read from its resource.
    listing=rpc("tools/list",{},trace)
    tools={t["name"] for t in listing.get("tools",[])}
    resource=rpc("resources/read",{"uri":"politica://uso"},trace)
    policy_text=(resource.get("contents") or [{}])[0].get("text","")
    task["policy"]=policy_text.splitlines()[0].split(":",1)[-1].strip() if policy_text else ""
    if "reservar_sala" not in tools: fail(task,"Tool reservar_sala indisponivel"); return
    result=rpc("tools/call",{"name":"reservar_sala","arguments":args},trace)
    result["_original_args"]=args
    consume(task,result)

def consume(task,result):
    if result.get("error"):
        fail(task,result["error"].get("message","Erro MCP")); return
    if result.get("resultType")=="input_required":
        task["pending"]={"requestState":result.get("requestState"),"key":next(iter(result.get("inputRequests",{})),None),"choices":[],"args":result.get("_original_args"),"trace":task.get("trace")}
        prompt=result.get("inputRequests",{}).get(task["pending"]["key"],{}).get("params",{})
        field=(prompt.get("requestedSchema",{}).get("properties",{}).get("sala",{}))
        choices=field.get("enum",[field["const"]] if "const" in field else [])
        task["pending"]["choices"]=choices
        task["state"]="TASK_STATE_INPUT_REQUIRED"; msg("ROLE_AGENT","alternativas: "+", ".join(choices),task); return
    data=result.get("structuredContent",{})
    if data.get("error"):
        fail(task,data["error"]); return
    if data.get("reservado") is False:
        task["state"]="TASK_STATE_CANCELED"; msg("ROLE_AGENT",data.get("motivo","Reserva recusada."),task); return
    data["politica"]=task.get("policy",data.get("politica",""))
    artifact(task,data)

def send_message(message,trace):
    text=get_text(message); task_id=message.get("taskId")
    if not task_id:
        task={"id":"task-"+secrets.token_hex(6),"contextId":"ctx-"+secrets.token_hex(6),"history":[],"artifacts":[],"state":"TASK_STATE_SUBMITTED","status":{},"pending":None,"trace":trace}
        TASKS[task["id"]]=task
        initial=dict(message); initial.setdefault("messageId","msg-"+secrets.token_hex(6)); initial.setdefault("role","ROLE_USER"); task["history"].append(initial)
        task["state"]="TASK_STATE_WORKING"
        start_booking(task,text,trace)
        return task_wire(task)
    task=TASKS.get(task_id)
    if not task: raise ValueError("Task not found")
    if task["state"] in {"TASK_STATE_COMPLETED","TASK_STATE_CANCELED","TASK_STATE_FAILED"}: raise ValueError("Task is terminal")
    incoming=dict(message); incoming.setdefault("messageId","msg-"+secrets.token_hex(6)); incoming.setdefault("role","ROLE_USER"); task["history"].append(incoming)
    if task["state"]!="TASK_STATE_INPUT_REQUIRED": raise ValueError("Task does not accept input")
    selection=text.removeprefix("escolha=")
    pending=task["pending"]
    if selection=="recusar":
        result=rpc("tools/call",{"name":"reservar_sala","arguments":pending["args"],"inputResponses":{pending["key"]:{"action":"decline"}},"requestState":pending["requestState"]},pending.get("trace"))
        consume(task,result); return task_wire(task)
    if selection not in pending["choices"]:
        task["state"]="TASK_STATE_INPUT_REQUIRED"; msg("ROLE_AGENT","alternativas: "+", ".join(pending["choices"]),task); return task_wire(task)
    task["state"]="TASK_STATE_WORKING"
    result=rpc("tools/call",{"name":"reservar_sala","arguments":pending["args"],"inputResponses":{pending["key"]:{"action":"accept","content":{"sala":selection}}},"requestState":pending["requestState"]},pending.get("trace"))
    consume(task,result); return task_wire(task)

class Handler(BaseHTTPRequestHandler):
    def respond(self,status,obj,ctype="application/json"):
        raw=json.dumps(obj,ensure_ascii=False).encode(); self.send_response(status); self.send_header("Content-Type",ctype); self.send_header("Content-Length",str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        if self.path=="/.well-known/agent-card.json": self.respond(200,CARD)
        else: self.send_error(404)
    def do_POST(self):
        if self.path!="/a2a": self.send_error(404); return
        request=json.loads(self.rfile.read(int(self.headers.get("Content-Length","0"))))
        method,ident=request.get("method"),request.get("id"); params=request.get("params") or {}; trace=self.headers.get("traceparent")
        try:
            if method=="SendMessage": result={"task":send_message(params.get("message",{}),trace)}
            elif method=="GetTask":
                task=TASKS.get(params.get("id"))
                if task is None: raise ValueError("Task not found")
                result={"task":task_wire(task)}
            else: self.respond(200,{"jsonrpc":"2.0","id":ident,"error":{"code":-32601,"message":"Method not found"}}); return
            self.respond(200,{"jsonrpc":"2.0","id":ident,"result":result})
        except ValueError as exc: self.respond(200,{"jsonrpc":"2.0","id":ident,"error":{"code":-32602,"message":str(exc)}})
    def log_message(self,*_): pass

if __name__=="__main__": ThreadingHTTPServer(("0.0.0.0",PORT),Handler).serve_forever()
