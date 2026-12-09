#!/usr/bin/env python3
"""Fila do Estúdio: processa os pedidos em estudio/pedidos/*.json (criados pela página
do Estúdio), um de cada vez, usando o gerador Agnes ligado no runner do GitHub Actions.

Cada resultado vai para <raiz do canal>/<pasta>/<nome>.(mp4|png), com um .json ao lado
guardando o prompt e as configurações usadas, e uma miniatura em estudio/miniaturas/.
O próprio pedido é atualizado (fila → gerando → pronto/falhou) para a página acompanhar."""
import json, os, re, subprocess, sys, time, unicodedata
from pathlib import Path
import requests

SERVER = os.environ.get("AGNES_URL", "http://127.0.0.1:8765")
ROOT = Path(__file__).resolve().parent.parent
PEDIDOS = ROOT / "estudio" / "pedidos"
MINIS = ROOT / "estudio" / "miniaturas"
TIMEOUT_VIDEO = int(os.environ.get("TIMEOUT_TAKE_MIN", "240")) * 60
LIMITE_EXECUCAO = time.time() + int(os.environ.get("LIMITE_MIN", "90")) * 60


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def git(*args, check=False):
    return subprocess.run(["git", *args], cwd=ROOT, check=check)


def git_salvar(conteudos, msg):
    """conteudos: {Path: bytes}. Pega o main mais novo, recoloca os arquivos e envia."""
    for tentativa in range(8):
        git("fetch", "-q", "origin", "main")
        git("reset", "-q", "--hard", "origin/main")
        for p, b in conteudos.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b)
        git("add", *map(str, conteudos), check=True)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("commit", "-q", "-m", msg, check=True)
        if git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return
        time.sleep(5 + tentativa * 5)
    log("AVISO: não consegui enviar ao main depois de 8 tentativas.")


def canais():
    return {c["id"]: c for c in json.loads((ROOT / "estudio" / "canais.json").read_text("utf-8"))["canais"]}


def slug(txt, n=5):
    t = unicodedata.normalize("NFKD", txt).encode("ascii", "ignore").decode().lower()
    palavras = re.findall(r"[a-z0-9]+", t)[:n]
    return "-".join(palavras) or "sem-titulo"


def esperar_servidor():
    for _ in range(90):
        try:
            if requests.get(f"{SERVER}/api/tasks", timeout=5).ok:
                return
        except requests.RequestException:
            pass
        time.sleep(2)
    sys.exit("Servidor Agnes não subiu. Veja o server.log nos artefatos da execução.")


def proximo_pedido():
    git("fetch", "-q", "origin", "main")
    git("reset", "-q", "--hard", "origin/main")
    fila = []
    for p in sorted(PEDIDOS.glob("*.json")):
        try:
            d = json.loads(p.read_text("utf-8"))
        except ValueError:
            continue
        if d.get("status") == "fila":
            fila.append((d.get("criado", ""), p, d))
    fila.sort(key=lambda x: x[0])
    return (fila[0][1], fila[0][2]) if fila else (None, None)


def salvar_pedido(path, pedido, extra=None, msg=None):
    conteudos = {path: json.dumps(pedido, ensure_ascii=False, indent=2).encode()}
    conteudos.update(extra or {})
    git_salvar(conteudos, msg or f"estúdio: pedido {pedido['id']} {pedido['status']}")


def arquivo(campo, caminho, abertos):
    p = ROOT / caminho
    if not p.exists():
        raise RuntimeError(f"imagem não encontrada no repositório: {caminho}")
    fh = open(p, "rb"); abertos.append(fh)
    tipo = "image/png" if p.suffix.lower() == ".png" else "image/webp" if p.suffix.lower() == ".webp" else "image/jpeg"
    return (campo, (p.name, fh, tipo))


def gerar_video(ped):
    modo = ped.get("modo", "t2v")
    data = {"prompt": ped["prompt"], "mode": modo, "duration": str(ped.get("duracao", 8)),
            "video_width": str(ped.get("largura", 720)), "video_height": str(ped.get("altura", 1280))}
    # A Agnes recusa (HTTP 400) o prompt negativo em imagem sem referência.
    if ped.get("negativo") and ped.get("referencias"):
        data["negative_prompt"] = ped["negativo"]
    files, abertos = [], []
    try:
        if modo == "keyframes":
            files.append(arquivo("first_frame_image", ped["primeiro_quadro"], abertos))
            if ped.get("ultimo_quadro"):
                files.append(arquivo("last_frame_image", ped["ultimo_quadro"], abertos))
        else:
            for ref in ped.get("referencias") or []:
                files.append(arquivo("reference_images", ref, abertos))
        r = requests.post(f"{SERVER}/api/tasks/simple", data=data, files=files or None, timeout=120)
    finally:
        for fh in abertos:
            fh.close()
    if not r.ok:
        raise RuntimeError(f"Agnes recusou o pedido (HTTP {r.status_code}): {r.text[:300]}")
    task = r.json()["task_id"]
    log(f"Vídeo enviado (tarefa {task}).")
    t0 = time.time()
    while True:
        time.sleep(30)
        try:
            st = requests.get(f"{SERVER}/api/tasks/{task}", timeout=30).json()
        except requests.RequestException as e:
            log(f"erro ao consultar ({e})"); continue
        status, msg = st.get("status"), st.get("current_message", "")
        if status == "completed":
            v = requests.get(f"{SERVER}/api/video/{task}", timeout=300)
            v.raise_for_status()
            return v.content, ".mp4"
        if status in ("failed", "error", "stopped"):
            raise RuntimeError(msg or status)
        if time.time() - t0 > TIMEOUT_VIDEO:
            raise RuntimeError("passou do tempo limite esperando a fila da Agnes")
        log(f"{status} - {msg[:120]}")


def gerar_imagem(ped):
    data = {"prompt": ped["prompt"], "size": ped.get("tamanho", "768x1344")}
    if ped.get("negativo"):
        data["negative_prompt"] = ped["negativo"]
    files, abertos = [], []
    try:
        for ref in ped.get("referencias") or []:
            files.append(arquivo("reference_images", ref, abertos))
        r = requests.post(f"{SERVER}/api/image/generate", data=data, files=files or None, timeout=900)
    finally:
        for fh in abertos:
            fh.close()
    if not r.ok:
        raise RuntimeError(f"Agnes recusou a imagem (HTTP {r.status_code}): {r.text[:300]}")
    task = r.json()["task_id"]
    img = requests.get(f"{SERVER}/api/image/{task}", timeout=120)
    img.raise_for_status()
    return img.content, ".png"


def miniatura(midia: Path):
    """JPG pequeno para a galeria não precisar baixar o arquivo inteiro."""
    destino = MINIS / midia.relative_to(ROOT).with_suffix(".jpg")
    destino.parent.mkdir(parents=True, exist_ok=True)
    filtro = "scale=360:-2"
    cmd = ["ffmpeg", "-v", "error", "-y"]
    cmd += ["-ss", "1", "-i", str(midia)] if midia.suffix == ".mp4" else ["-i", str(midia)]
    cmd += ["-frames:v", "1", "-vf", filtro, "-q:v", "5", str(destino)]
    if subprocess.run(cmd).returncode != 0 and midia.suffix == ".mp4":
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(midia), "-frames:v", "1", "-vf", filtro, "-q:v", "5", str(destino)])
    return destino if destino.exists() else None


def processar(path, ped):
    canal = canais().get(ped.get("canal"))
    if not canal:
        raise RuntimeError(f"canal desconhecido: {ped.get('canal')}")
    pasta = re.sub(r"[^a-z0-9-]", "", slug(ped.get("pasta") or "geral", 8)) or "geral"
    ped["status"] = "gerando"; ped["inicio"] = time.strftime("%Y-%m-%d %H:%M")
    salvar_pedido(path, ped)

    conteudo, ext = (gerar_imagem if ped.get("tipo") == "imagem" else gerar_video)(ped)
    nome = f"{time.strftime('%Y%m%d-%H%M')}-{slug(ped.get('titulo') or ped['prompt'])}"
    destino = ROOT / canal["raiz"] / pasta / f"{nome}{ext}"
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_bytes(conteudo)
    info = {k: ped.get(k) for k in ("tipo", "titulo", "canal", "pasta", "prompt", "negativo", "modo", "duracao",
                                     "largura", "altura", "tamanho", "referencias", "primeiro_quadro", "ultimo_quadro")
            if ped.get(k) not in (None, "", [])}
    info.update(gerado=time.strftime("%Y-%m-%d %H:%M"), pedido=ped["id"])
    extra = {destino: conteudo, destino.with_suffix(".json"): json.dumps(info, ensure_ascii=False, indent=2).encode()}
    mini = miniatura(destino)
    if mini:
        extra[mini] = mini.read_bytes()
    ped.update(status="pronto", saida=str(destino.relative_to(ROOT)), fim=time.strftime("%Y-%m-%d %H:%M"))
    salvar_pedido(path, ped, extra, f"estúdio: {ped.get('tipo', 'video')} pronto em {ped['saida']}")
    log(f"PRONTO: {ped['saida']} ({len(conteudo)//1024} KB)")


def main():
    esperar_servidor()
    feitos = 0
    while time.time() < LIMITE_EXECUCAO:
        path, ped = proximo_pedido()
        if not path:
            break
        log(f"Pedido {ped['id']}: {ped.get('tipo', 'video')} – {ped['prompt'][:80]}")
        try:
            processar(path, ped)
        except Exception as e:  # registra e segue para o próximo
            log(f"FALHOU: {e}")
            ped = json.loads(path.read_text("utf-8")) if path.exists() else ped
            ped.update(status="falhou", mensagem=str(e)[:500], fim=time.strftime("%Y-%m-%d %H:%M"))
            salvar_pedido(path, ped)
        feitos += 1
    log(f"Fila vazia. Pedidos processados nesta execução: {feitos}.")


if __name__ == "__main__":
    main()
