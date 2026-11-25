from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class Articulo:
    id: int
    fuente: str
    region: str
    titulo: str
    resumen: str
    url: str
    fecha: datetime | None
    texto: str = ""  # texto completo extraído (solo para los artículos seleccionados)
    completo: bool = False  # True si `texto` es el artículo real y no el resumen RSS de reserva
    imagen: str = ""  # foto principal del medio (RSS u og:image); se enlaza, no se descarga


@dataclass
class AlertaSesgo:
    """Sesgo detectado por el analista en el texto de una fuente (uso interno)."""
    tema: int          # nº de TEMA en el dossier (1..n)
    fuente: str
    tipo: str          # lenguaje_cargado | encuadre | omision | atribucion_asimetrica | opinion_como_hecho
    fragmento: str     # cita literal del texto de la fuente
    explicacion: str


@dataclass
class Tema:
    titulo: str
    seccion: str
    importancia: int
    ids: list[int]
    articulos: list[Articulo] = field(default_factory=list)
    alertas: list[AlertaSesgo] = field(default_factory=list)
    # Lo rellena el archivista si el tema ya salió en la edición anterior y hoy hay novedad
    seguimiento: str = ""   # qué ha cambiado respecto a lo publicado
    titular_previo: str = ""  # titular de la edición anterior (para no repetirlo)
    breve: bool = False       # noticia corta de la sección de breves (p. ej. Euskadi)
    zona: str = ""            # zona geográfica del hecho (para el tope de temas por zona)
    conflicto: bool = False   # guerra, ataque o consecuencia directa (para el tope de conflictos)
    buena: bool = False       # sección de buenas noticias (extensión: fuera del presupuesto)
