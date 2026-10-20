import argparse
import atexit
import faulthandler
import logging
import pathlib
import sys
import time
import tracemalloc
from itertools import batched, chain
from multiprocessing import Pool, cpu_count
from pathlib import Path

import cv2
import numpy as np
import shapely
from PIL import Image

import augment
import clip
import geom
import storage
import tilesource
import transform

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger("main")

img_size = 224
clip_batch_size = 16
nproc = min(8, max(1, cpu_count() - 2))


def rasterize_tile(tile, img_size=224):
    geoms = shapely.GeometryCollection([o.geom for o in tile.objects])
    obj = transform.fit(geoms, (0, 0, img_size, img_size), keep_aspect=True)
    return clip.rasterize_geometry(obj.geoms)


def pipeline(baseTile: tilesource.Tile) -> list[tilesource.Tile]:
    start = time.time()
    sliced = tilesource.slice_by_type(baseTile)Z
    buildings = filter(lambda tile: "building" in tile.objects[0].tags, sliced)
    united = map(augment.unite_tile, buildings)
    variants = list(chain.from_iterable(map(augment.variants, united)))
    count_before = len(variants)
    logger.info(
        "augmented tile %s in %d seconds: variants=%d", baseTile, time.time() - start, count_before
    )
    variants = list(filter(lambda tile: len(tile.objects) == 3, variants))
    logger.info(
        "reduced number of variants for %s from %d to %d", baseTile, count_before, len(variants)
    )
    return variants

class ShapeParser(argparse.Action):
    def __init__(self, option_strings, dest, nargs=None, **kwargs):
        if nargs is not None:
            raise ValueError("nargs not allowed")
        super().__init__(option_strings, dest, **kwargs)

    def __call__(self, parser, namespace, values, option_string=None):
        values = shapely.box(*map(float, values.split(",")))
        setattr(namespace, self.dest, values)

def parseBounds(*args, **kwargs):
    """Parse bounds from a string of four comma-separated floats."""
    print("Parsing bounds:", args, kwargs)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate tile stream tiles from the database.")
    parser.add_argument("db_path", type=str, help="Path to the duckdb file with the tiles")
    parser.add_argument("--tile_size_km", type=float, help="Tile size in km (e.g., 10)")
    parser.add_argument(
        "--border_size_km", type=float, help="Border size in km (e.g., 1)", default=0
    )
    parser.add_argument("index", type=str, help="Target where to dump the search index")
    parser.add_argument(
        "--bounds",
        action=ShapeParser,
        help="Region bounds as four comma-separated floats: lon,lat,lon,lat",
    )
    args = parser.parse_args()

    bounds = args.bounds
    logger.info("using bounds %s", bounds)

    generator = clip.CLIPEmbeddingGenerator()
    index = storage.Storage(pathlib.Path(args.index), generator.embedding_dim)

    root_dir = Path("debug/variants")
    with Pool(nproc) as p:
        baseTiles = tilesource.from_db(args.db_path, args.tile_size_km, args.border_size_km, bounds)

        i = 0
        for tiles in batched(
            chain.from_iterable(p.imap_unordered(pipeline, filter(lambda x: x.objects, baseTiles))),
            clip_batch_size,
        ):
            start = time.time()
            imgs = [rasterize_tile(v, img_size) for v in tiles]
            for img, tile in zip(imgs, tiles):
                debug_dir = root_dir / f"{tile.x}_{tile.y}_{tile.zoom}"
                debug_dir.mkdir(parents=True, exist_ok=True)
                img_path = debug_dir / "input.png"
                while img_path.exists():
                    img_path = debug_dir / f"input_{int(time.time())}.png"
                img.save(str(img_path))

            logger.info("generated rasters for tiles %s... %s", tiles[0], tiles[-1])
            i += len(tiles)
            continue

            embs = generator.generate_batch_embeddings(imgs)
            logger.info("generated embeddings for tiles %s... %s", tiles[0], tiles[-1])
            for tile, emb in zip(tiles, embs):
                index.add(i, storage.TileEmbedding(tile=(tile.x, tile.y, tile.zoom), vector=emb))
                i += 1
            emb_time = time.time()
            logger.info(
                "generated %d (%d total) embeddings in %ds for tiles: %s... %s",
                len(embs),
                i,
                emb_time - start,
                tiles[0],
                tiles[-1],
            )
    print("HERE", i)
    index.flush()
