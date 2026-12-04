"""Reclassify existing pharmacy SKUs without editing their commercial data."""

import argparse
import unicodedata

from database import SessionLocal
from models import MarketplaceCategory, MarketplaceProduct


def normalized(value):
    return "".join(
        char for char in unicodedata.normalize("NFD", value.casefold().strip())
        if not unicodedata.combining(char)
    )


def reclassify(db, *, apply=False):
    categories = db.query(MarketplaceCategory).all()

    def category_id(name):
        return next(c.id for c in categories if normalized(c.name) == name)

    oils_from = category_id("aceites esenciales")
    oils_to = category_id("aceites esenciales de grado terapeutico")
    capsules_from = category_id("capsulas")
    capsules_to = category_id("capsulas con fitocannabinoides")
    products = db.query(MarketplaceProduct).filter(
        MarketplaceProduct.category_id.in_([oils_from, capsules_from])
    ).with_for_update().all()
    moves = []
    for product in products:
        if product.category_id == oils_from:
            target = oils_to
        elif all(word in normalized(product.name)
                 for word in ("fitocannabinoides", "cbd", "cbg")):
            target = capsules_to
        else:
            continue
        moves.append((product.id, product.name, target))
        if apply:
            product.category_id = target

    for product_id, name, target in sorted(moves):
        print(f"{product_id}\t{name}\t{target}")
    if apply:
        db.commit()
    else:
        db.rollback()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    with SessionLocal() as session:
        reclassify(session, apply=parser.parse_args().apply)
