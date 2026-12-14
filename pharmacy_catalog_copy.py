"""One-time, text-only corrections for the pharmacy catalog."""
from sqlalchemy import text


DESCRIPTION = (
    "Cada cápsula contiene betaglucano insoluble de Saccharomyces cerevisiae, "
    "con enlaces β-1,3 y β-1,6. Los macrófagos, células que forman parte de la "
    "primera línea de defensa del sistema inmunológico, reconocen esta estructura."
)
BENEFITS = (
    "Se estudia el papel de este betaglucano en la activación de los macrófagos "
    "y de las células natural killer (NK), así como su posible contribución "
    "a las defensas de las vías respiratorias."
)

# Only replace the previous pair of fields. Preserve independent edits by Farmacia.
PREVIOUS_DESCRIPTION = (
    "Fortalece la inmunidad innata, regula la microbiota y protege mucosas y tejidos, "
    "ayudando a prevenir y tratar infecciones fúngicas. Usos principales: Candidiasis, "
    "onicomicosis y micosis cutáneas Prevención en inmunosupresión Coadyuvante en terapias "
    "antifúngicas Restaurador de microbiota e inmunomodulador Antioxidante y protector celular 3."
)
PREVIOUS_BENEFITS = "hongos, cabello y uñas, inmunidad, antioxidante, microbiota."


def update_beta_glucan_copy(db):
    claimed = db.execute(text(
        "INSERT INTO app_cleanup_log (cleanup_key) VALUES ('pharmacy_beta_glucan_20261214') "
        "ON CONFLICT (cleanup_key) DO NOTHING RETURNING cleanup_key"
    )).scalar()
    if claimed is None:
        return

    db.execute(text("""
        UPDATE marketplace_products
           SET description = :description, benefits = :benefits, updated_at = CURRENT_TIMESTAMP
         WHERE id = :id AND name = :name AND category_id = 13 AND archived_at IS NULL
           AND description = :previous_description AND benefits = :previous_benefits
    """), [
        dict(id=product_id, name=f"Beta glucano - cápsulas — {size} cáp",
             description=DESCRIPTION, benefits=BENEFITS,
             previous_description=PREVIOUS_DESCRIPTION, previous_benefits=PREVIOUS_BENEFITS)
        for product_id, size in ((258, 30), (259, 60), (260, 90))
    ])
