import io
import logging
import os
import re
import secrets
from pathlib import Path
from typing import List, Literal, Optional, Tuple

import requests
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.staticfiles import StaticFiles
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps, UnidentifiedImageError
from pydantic import BaseModel

from storage import StoryStorage, gerar_hash_story

load_dotenv()

logger = logging.getLogger("uvicorn.error")

app = FastAPI(title="FastAPI + Pillow Story Generator", version="1.0.0")
storage = StoryStorage()

if storage.backend == "local":
    app.mount("/stories", StaticFiles(directory=str(storage.local_dir)), name="stories")


class StoryReq(BaseModel):
    imagemUrl: str
    nome: str
    preco: str
    cor: Optional[str] = ""
    tamanho: Optional[str] = ""
    sku: Optional[str] = ""
    modo_enquadramento: Literal["original", "story_9_16"] = "original"


def validar_api_key(x_api_key: Optional[str] = Header(default=None, alias="X-API-Key")) -> None:
    """Valida o header X-API-Key quando API_KEY está definida no ambiente."""
    api_key = os.getenv("API_KEY", "").strip()
    if not api_key:
        logger.warning("API_KEY não configurada; validação de X-API-Key desabilitada.")
        return
    if not x_api_key or not secrets.compare_digest(x_api_key, api_key):
        raise HTTPException(status_code=401, detail="X-API-Key inválida ou ausente.")


BASE_DIR = Path(__file__).resolve().parent


def carregar_fonte(tamanho: int, peso: str = "medium") -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Carrega fonte condensada TTF (Barlow Condensed) com fallback para sistema."""
    arquivo_local = (
        "BarlowCondensed-Regular.ttf" if peso == "regular" else "BarlowCondensed-Medium.ttf"
    )
    caminhos = [
        str(BASE_DIR / "fonts" / arquivo_local),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "C:/Windows/Fonts/arialbd.ttf",
        "arialbd.ttf",
    ]
    for caminho in caminhos:
        try:
            return ImageFont.truetype(caminho, tamanho)
        except OSError:
            continue
    return ImageFont.load_default()


def _medir_texto(
    draw: ImageDraw.ImageDraw,
    texto: str,
    fonte: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> Tuple[int, int]:
    bbox = draw.textbbox((0, 0), texto, font=fonte)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _quebrar_linhas(
    draw: ImageDraw.ImageDraw,
    texto: str,
    fonte: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_largura: int,
) -> Tuple[List[str], bool]:
    """Quebra texto em múltiplas linhas respeitando max_largura sem truncar palavras."""
    palavras = texto.split()
    if not palavras:
        return [""], True

    linhas: List[str] = []
    linha_atual = ""
    coube_sem_corte_palavra = True

    for palavra in palavras:
        candidata = f"{linha_atual} {palavra}".strip()
        largura, _ = _medir_texto(draw, candidata, fonte)
        if largura <= max_largura:
            linha_atual = candidata
            continue

        if linha_atual:
            linhas.append(linha_atual)
            linha_atual = ""

        largura_palavra, _ = _medir_texto(draw, palavra, fonte)
        if largura_palavra <= max_largura:
            linha_atual = palavra
        else:
            coube_sem_corte_palavra = False
            parte = ""
            for ch in palavra:
                if _medir_texto(draw, parte + ch, fonte)[0] <= max_largura:
                    parte += ch
                else:
                    if parte:
                        linhas.append(parte)
                    parte = ch
            linha_atual = parte

    if linha_atual:
        linhas.append(linha_atual)

    return linhas, coube_sem_corte_palavra


def _ajustar_bloco_texto(
    draw: ImageDraw.ImageDraw,
    texto: str,
    max_largura: int,
    tamanho_inicial: int,
    tamanho_minimo: int,
    max_linhas: int = 3,
    espacamento_linha: int = 10,
    peso: str = "medium",
) -> Tuple[ImageFont.FreeTypeFont | ImageFont.ImageFont, List[str], int, int, List[int]]:
    """Ajusta fonte e quebra de linhas para caber em max_largura sem cortar texto."""
    melhor = None
    for tamanho in range(tamanho_inicial, tamanho_minimo - 1, -2):
        fonte = carregar_fonte(tamanho, peso=peso)
        linhas, sem_quebra_forcada = _quebrar_linhas(draw, texto, fonte, max_largura)
        medidas = [_medir_texto(draw, linha, fonte) for linha in linhas]
        largura_bloco = max((w for w, _ in medidas), default=0)
        alturas = [h for _, h in medidas]
        altura_bloco = sum(alturas) + espacamento_linha * max(0, len(linhas) - 1)
        melhor = (fonte, linhas, largura_bloco, altura_bloco, alturas)
        if sem_quebra_forcada and len(linhas) <= max_linhas and largura_bloco <= max_largura:
            return melhor

    assert melhor is not None
    return melhor


def _desenhar_linhas_centralizadas(
    draw: ImageDraw.ImageDraw,
    linhas: List[str],
    alturas: List[int],
    fonte: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    centro_x: int,
    y_inicial: int,
    cor: Tuple[int, int, int],
    espacamento_linha: int = 10,
) -> None:
    y = y_inicial
    for linha, altura in zip(linhas, alturas):
        bbox = draw.textbbox((0, 0), linha, font=fonte)
        largura = bbox[2] - bbox[0]
        x = centro_x - largura // 2 - bbox[0]
        draw.text((x, y - bbox[1]), linha, fill=cor, font=fonte)
        y += altura + espacamento_linha


def _abrir_imagem_rgb(conteudo: bytes) -> Image.Image:
    """Abre imagem (incluindo .webp com transparência) e converte para RGB com fundo branco."""
    img = Image.open(io.BytesIO(conteudo))
    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        fundo = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        fundo.paste(rgba, mask=rgba.split()[3])
        return fundo.convert("RGB")
    return img.convert("RGB")


def _desenhar_icone_link(tamanho: int) -> Image.Image:
    """Desenha o ícone de link colorido (estilo sticker do Instagram) com anti-aliasing."""
    escala = 4
    s = tamanho * escala
    mask = Image.new("L", (s, s), 0)
    md = ImageDraw.Draw(mask)

    esp = max(4, int(s * 0.11))
    # Dois elos horizontais que serão rotacionados em -45 graus
    w_elo = int(s * 0.44)
    h_elo = int(s * 0.24)
    cy = s // 2

    # Elo esquerdo e elo direito
    md.rounded_rectangle(
        [int(s * 0.10), cy - h_elo // 2, int(s * 0.10) + w_elo, cy + h_elo // 2],
        radius=h_elo // 2,
        outline=255,
        width=esp,
    )
    md.rounded_rectangle(
        [s - int(s * 0.10) - w_elo, cy - h_elo // 2, s - int(s * 0.10), cy + h_elo // 2],
        radius=h_elo // 2,
        outline=255,
        width=esp,
    )
    # Traço central conectando os elos
    md.line(
        [(int(s * 0.38), cy), (int(s * 0.62), cy)],
        fill=255,
        width=esp,
    )

    mask = mask.rotate(45, resample=Image.Resampling.BICUBIC)

    # Gradiente laranja -> magenta -> roxo
    grad = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    px = grad.load()
    c1 = (245, 133, 41)   # laranja
    c2 = (221, 42, 123)   # magenta
    c3 = (129, 52, 175)   # roxo
    for x in range(s):
        t = x / max(1, s - 1)
        if t < 0.5:
            k = t * 2
            r = int(c1[0] + (c2[0] - c1[0]) * k)
            g = int(c1[1] + (c2[1] - c1[1]) * k)
            b = int(c1[2] + (c2[2] - c1[2]) * k)
        else:
            k = (t - 0.5) * 2
            r = int(c2[0] + (c3[0] - c2[0]) * k)
            g = int(c2[1] + (c3[1] - c2[1]) * k)
            b = int(c2[2] + (c3[2] - c2[2]) * k)
        for y in range(s):
            px[x, y] = (r, g, b, 255)

    grad.putalpha(mask)
    return grad.resize((tamanho, tamanho), Image.Resampling.LANCZOS)


def _normalizar_preco(preco: str) -> str:
    """Normaliza o preço para evitar duplicação de 'R$' (ex.: 'R$ R$ 79,99')."""
    limpo = re.sub(r"^(?:r\$\s*)+", "", preco.strip(), flags=re.IGNORECASE).strip()
    return f"R$ {limpo}" if limpo else ""


def _renderizar_story_jpeg(img: Image.Image, req: StoryReq) -> bytes:
    """Renderiza a imagem em JPEG com sticker no modo 'original' ou 'story_9_16'."""
    if req.modo_enquadramento == "story_9_16":
        w, h = 1080, 1920
        bg = img.resize((w, h), Image.Resampling.LANCZOS).filter(ImageFilter.GaussianBlur(28))

        img_ratio = img.width / img.height
        target_ratio = w / h
        if img_ratio > target_ratio:
            new_w = w
            new_h = int(w / img_ratio)
        else:
            new_h = h
            new_w = int(h * img_ratio)

        fg = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        canvas = bg.copy()
        canvas.paste(fg, ((w - new_w) // 2, (h - new_h) // 2))
        jpeg_quality = 90
    else:
        max_w = 1080
        if img.width > max_w:
            new_w = max_w
            new_h = max(1, round(img.height * (max_w / img.width)))
            canvas = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
        else:
            canvas = img.copy()
        w, h = canvas.size
        jpeg_quality = 92

    draw = ImageDraw.Draw(canvas)

    preco_fmt = _normalizar_preco(req.preco)
    nome_fmt = req.nome.strip().upper()
    titulo = f"{nome_fmt} {preco_fmt}".strip() if preco_fmt else nome_fmt
    variacao = " • ".join([x.strip() for x in [req.tamanho, req.cor] if x and x.strip()])

    pad_x, pad_y = 36, 22
    icon_size = 54
    icon_gap = 18
    max_box_w = max(240, w - 100)
    max_texto_w = max(120, max_box_w - 2 * pad_x - icon_size - icon_gap)

    fonte_t, linhas_t, texto_w_t, texto_h_t, alturas_t = _ajustar_bloco_texto(
        draw=draw,
        texto=titulo,
        max_largura=max_texto_w,
        tamanho_inicial=54,
        tamanho_minimo=28,
        max_linhas=3,
        espacamento_linha=8,
        peso="medium",
    )
    conteudo_w = icon_size + icon_gap + texto_w_t
    min_box_w = min(420, max_box_w)
    box_w = max(min_box_w, min(max_box_w, conteudo_w + 2 * pad_x))
    box_h = max(icon_size, texto_h_t) + 2 * pad_y

    var_w = 0
    var_h = 0
    gap = 0
    v_pad_x, v_pad_y = 26, 12
    if variacao:
        max_var_w = max(200, w - 160)
        fonte_v, linhas_v, texto_w_v, texto_h_v, alturas_v = _ajustar_bloco_texto(
            draw=draw,
            texto=variacao,
            max_largura=max_var_w - 2 * v_pad_x,
            tamanho_inicial=34,
            tamanho_minimo=20,
            max_linhas=2,
            espacamento_linha=6,
            peso="regular",
        )
        min_var_w = min(240, max_var_w)
        var_w = max(min_var_w, min(max_var_w, texto_w_v + 2 * v_pad_x))
        var_h = texto_h_v + 2 * v_pad_y

    altura_total = box_h + (gap + var_h if variacao else 0)
    if req.modo_enquadramento == "story_9_16":
        y0 = min(1360, h - 80 - altura_total)
    else:
        margem_inferior = max(32, min(80, int(h * 0.055)))
        y0 = max(20, h - margem_inferior - altura_total)
    x0 = (w - box_w) // 2

    draw.rounded_rectangle(
        [x0, y0, x0 + box_w, y0 + box_h],
        radius=26,
        fill=(232, 232, 234),
    )

    icone = _desenhar_icone_link(icon_size)
    icon_x = x0 + pad_x
    icon_y = y0 + (box_h - icon_size) // 2
    canvas.paste(icone, (icon_x, icon_y), icone)

    texto_centro_x = icon_x + icon_size + icon_gap + texto_w_t // 2
    texto_y_inicial = y0 + (box_h - texto_h_t) // 2
    _desenhar_linhas_centralizadas(
        draw=draw,
        linhas=linhas_t,
        alturas=alturas_t,
        fonte=fonte_t,
        centro_x=texto_centro_x,
        y_inicial=texto_y_inicial,
        cor=(18, 18, 20),
        espacamento_linha=8,
    )

    if variacao:
        vx0 = (w - var_w) // 2
        vy0 = y0 + box_h + gap
        draw.rectangle(
            [vx0, vy0, vx0 + var_w, vy0 + var_h],
            fill=(14, 14, 16),
        )
        _desenhar_linhas_centralizadas(
            draw=draw,
            linhas=linhas_v,
            alturas=alturas_v,
            fonte=fonte_v,
            centro_x=w // 2,
            y_inicial=vy0 + v_pad_y,
            cor=(190, 190, 195),
            espacamento_linha=6,
        )

    buffer = io.BytesIO()
    canvas.save(buffer, format="JPEG", quality=jpeg_quality, optimize=True)
    return buffer.getvalue()


@app.get("/health")
def health() -> dict:
    """Endpoint de verificação de saúde da API."""
    return {"status": "ok", "storage": storage.backend}


@app.post("/gerar-story", dependencies=[Depends(validar_api_key)])
def gerar_story(req: StoryReq) -> dict:
    """Gera (ou retorna do cache) um story JPEG no modo 'original' ou 'story_9_16'."""
    chave = gerar_hash_story(
        req.imagemUrl,
        req.nome,
        req.preco,
        req.cor or "",
        req.tamanho or "",
        req.modo_enquadramento,
    )
    nome_arq = f"story_{chave}.jpg"

    if storage.existe(nome_arq):
        return {
            "sucesso": True,
            "arquivo": nome_arq,
            "url": storage.url_publica(nome_arq),
            "cache": True,
        }

    try:
        resp = requests.get(
            req.imagemUrl,
            timeout=25,
            headers={"User-Agent": "Mozilla/5.0 (compatible; StoryGenerator/1.0)"},
        )
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Falha ao baixar imagem: {exc}") from exc

    try:
        img = _abrir_imagem_rgb(resp.content)
    except (UnidentifiedImageError, OSError) as exc:
        raise HTTPException(status_code=400, detail=f"Imagem inválida ou formato não suportado: {exc}") from exc

    jpeg_bytes = _renderizar_story_jpeg(img, req)
    url = storage.salvar(nome_arq, jpeg_bytes)

    return {
        "sucesso": True,
        "arquivo": nome_arq,
        "url": url,
        "cache": False,
    }
