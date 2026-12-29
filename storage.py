import hashlib
import os
from pathlib import Path
from typing import Optional

import boto3
from botocore.exceptions import ClientError


def gerar_hash_story(
    imagem_url: str,
    nome: str,
    preco: str,
    cor: str = "",
    tamanho: str = "",
    modo_enquadramento: str = "original",
) -> str:
    """Gera um hash determinístico a partir dos dados que definem a imagem do story."""
    partes = [
        imagem_url.strip(),
        nome.strip(),
        preco.strip(),
        (cor or "").strip(),
        (tamanho or "").strip(),
        modo_enquadramento.strip(),
    ]
    assinatura = "|".join(partes)
    return hashlib.sha256(assinatura.encode("utf-8")).hexdigest()[:32]


class StoryStorage:
    """Gerencia cache e persistência de stories em disco local ou bucket S3/Cloudflare R2."""

    def __init__(self) -> None:
        backend = os.getenv("STORAGE_BACKEND", "local").strip().lower()
        self.backend = "s3" if backend in {"s3", "r2"} else "local"

        self.local_dir = Path(os.getenv("LOCAL_STORAGE_DIR", "stories")).resolve()
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")

        self.s3_bucket = os.getenv("S3_BUCKET", "").strip()
        self.s3_endpoint_url = os.getenv("S3_ENDPOINT_URL", "").strip() or None
        self.s3_region = os.getenv("S3_REGION", "auto").strip() or "auto"
        self.s3_access_key = os.getenv("S3_ACCESS_KEY_ID", "").strip()
        self.s3_secret_key = os.getenv("S3_SECRET_ACCESS_KEY", "").strip()
        self.s3_public_url = os.getenv("S3_PUBLIC_URL", "").strip().rstrip("/")
        self.s3_prefix = os.getenv("S3_PREFIX", "stories").strip().strip("/")

        self._s3_client = None

        if self.backend == "local":
            self.local_dir.mkdir(parents=True, exist_ok=True)
        elif not self.s3_bucket:
            raise ValueError("S3_BUCKET deve ser configurado quando STORAGE_BACKEND=s3/r2.")

    def _get_s3_client(self):
        if self._s3_client is None:
            kwargs = {
                "service_name": "s3",
                "region_name": self.s3_region,
            }
            if self.s3_endpoint_url:
                kwargs["endpoint_url"] = self.s3_endpoint_url
            if self.s3_access_key and self.s3_secret_key:
                kwargs["aws_access_key_id"] = self.s3_access_key
                kwargs["aws_secret_access_key"] = self.s3_secret_key
            self._s3_client = boto3.client(**kwargs)
        return self._s3_client

    def _s3_key(self, nome_arquivo: str) -> str:
        return f"{self.s3_prefix}/{nome_arquivo}" if self.s3_prefix else nome_arquivo

    def existe(self, nome_arquivo: str) -> bool:
        """Verifica se o arquivo já existe no cache (local ou S3/R2)."""
        if self.backend == "local":
            return (self.local_dir / nome_arquivo).is_file()

        client = self._get_s3_client()
        try:
            client.head_object(Bucket=self.s3_bucket, Key=self._s3_key(nome_arquivo))
            return True
        except ClientError as exc:
            codigo = exc.response.get("Error", {}).get("Code", "")
            if codigo in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise

    def url_publica(self, nome_arquivo: str) -> str:
        """Retorna a URL pública .jpg para o arquivo armazenado."""
        if self.backend == "local":
            return f"{self.public_base_url}/stories/{nome_arquivo}"

        key = self._s3_key(nome_arquivo)
        if self.s3_public_url:
            return f"{self.s3_public_url}/{key}"
        if self.s3_endpoint_url:
            return f"{self.s3_endpoint_url.rstrip('/')}/{self.s3_bucket}/{key}"
        return f"https://{self.s3_bucket}.s3.{self.s3_region}.amazonaws.com/{key}"

    def salvar(self, nome_arquivo: str, conteudo: bytes) -> str:
        """Salva os bytes JPEG no backend configurado e retorna a URL pública."""
        if self.backend == "local":
            destino = self.local_dir / nome_arquivo
            destino.parent.mkdir(parents=True, exist_ok=True)
            destino.write_bytes(conteudo)
            return self.url_publica(nome_arquivo)

        client = self._get_s3_client()
        client.put_object(
            Bucket=self.s3_bucket,
            Key=self._s3_key(nome_arquivo),
            Body=conteudo,
            ContentType="image/jpeg",
            CacheControl="public, max-age=31536000, immutable",
        )
        return self.url_publica(nome_arquivo)
