from dotenv import load_dotenv
load_dotenv(".env")

import os
import random
import re
import sys
import uuid
from decimal import Decimal, ROUND_HALF_UP
import psycopg
from psycopg.rows import dict_row

INDIAN_MEDICINES = [
    {"brand": "Dolo 650 Tablet", "generic": "Paracetamol", "strength": "650mg", "form": "Tablet", "mrp": Decimal("30.90"), "pack": 15, "rx": False},
    {"brand": "Pan 40 Tablet", "generic": "Pantoprazole", "strength": "40mg", "form": "Tablet", "mrp": Decimal("155.00"), "pack": 15, "rx": True},
    {"brand": "Pan-D Capsule PR", "generic": "Pantoprazole + Domperidone", "strength": "40mg/30mg", "form": "Capsule", "mrp": Decimal("199.00"), "pack": 15, "rx": True},
    {"brand": "Augmentin 625 Duo Tablet", "generic": "Amoxicillin + Clavulanic Acid", "strength": "625mg", "form": "Tablet", "mrp": Decimal("223.40"), "pack": 10, "rx": True},
    {"brand": "Clavam 625 Tablet", "generic": "Amoxicillin + Clavulanic Acid", "strength": "625mg", "form": "Tablet", "mrp": Decimal("223.00"), "pack": 10, "rx": True},
    {"brand": "Azithral 500 Tablet", "generic": "Azithromycin", "strength": "500mg", "form": "Tablet", "mrp": Decimal("132.00"), "pack": 5, "rx": True},
    {"brand": "Shelcal 500 Tablet", "generic": "Calcium + Vitamin D3", "strength": "500mg", "form": "Tablet", "mrp": Decimal("144.30"), "pack": 15, "rx": False},
    {"brand": "Allegra 120mg Tablet", "generic": "Fexofenadine", "strength": "120mg", "form": "Tablet", "mrp": Decimal("218.80"), "pack": 10, "rx": False},
    {"brand": "Montair LC Tablet", "generic": "Montelukast + Levocetirizine", "strength": "10mg/5mg", "form": "Tablet", "mrp": Decimal("205.00"), "pack": 10, "rx": True},
    {"brand": "Thyronorm 50mcg Tablet", "generic": "Levothyroxine", "strength": "50mcg", "form": "Tablet", "mrp": Decimal("198.00"), "pack": 120, "rx": True},
    {"brand": "Glycomet-GP 2 Tablet", "generic": "Glimepiride + Metformin", "strength": "2mg/500mg", "form": "Tablet", "mrp": Decimal("142.50"), "pack": 15, "rx": True},
    {"brand": "Rosuvas 10 Tablet", "generic": "Rosuvastatin", "strength": "10mg", "form": "Tablet", "mrp": Decimal("296.00"), "pack": 15, "rx": True},
    {"brand": "Ecosprin 75 Tablet", "generic": "Aspirin", "strength": "75mg", "form": "Tablet", "mrp": Decimal("5.50"), "pack": 14, "rx": False},
    {"brand": "Limcee 500mg Chewable Tablet", "generic": "Vitamin C", "strength": "500mg", "form": "Tablet", "mrp": Decimal("24.75"), "pack": 15, "rx": False},
    {"brand": "Becosules Z Capsule", "generic": "B-Complex + Vitamin C + Zinc", "strength": "Standard", "form": "Capsule", "mrp": Decimal("54.80"), "pack": 20, "rx": False},
]


def is_text_type(dt: str) -> bool:
    t = (dt or "").lower()
    return t == "text" or t.startswith("character varying") or t.startswith("varchar")


def is_bool_type(dt: str) -> bool:
    return (dt or "").lower().startswith("bool")


def is_uuid_type(dt: str) -> bool:
    return "uuid" in (dt or "").lower()


def is_int_type(dt: str) -> bool:
    t = (dt or "").lower()
    return any(k in t for k in ("int", "serial"))


def is_decimal_type(dt: str) -> bool:
    t = (dt or "").lower()
    return any(k in t for k in ("numeric", "decimal", "double precision", "real", "float"))


def get_columns(conn, table_name: str) -> list[dict]:
    return conn.execute(
        """
        SELECT a.attname AS column_name,
               pg_catalog.format_type(a.atttypid, a.atttypmod) AS data_type,
               (a.attnotnull AND d.adbin IS NULL) AS required,
               (d.adbin IS NOT NULL) AS has_default
        FROM pg_catalog.pg_attribute a
        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
        WHERE n.nspname = 'public'
          AND c.relname = %s
          AND a.attnum > 0
          AND NOT a.attisdropped
          AND a.attgenerated = ''
        ORDER BY a.attnum;
        """,
        (table_name,),
    ).fetchall()


def get_foreign_keys(conn, table_name: str) -> dict[str, tuple[str, str]]:
    rows = conn.execute(
        """
        SELECT a.attname AS col_name,
               c_ref.relname AS ref_table,
               a_ref.attname AS ref_col
        FROM pg_catalog.pg_constraint con
        JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_class c_ref ON c_ref.oid = con.confrelid
        JOIN pg_catalog.pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = ANY(con.conkey)
        JOIN pg_catalog.pg_attribute a_ref ON a_ref.attrelid = con.confrelid AND a_ref.attnum = ANY(con.confkey)
        WHERE n.nspname = 'public'
          AND c.relname = %s
          AND con.contype = 'f';
        """,
        (table_name,),
    ).fetchall()
    return {r["col_name"]: (r["ref_table"], r["ref_col"]) for r in rows}


def get_check_literals(conn, table_name: str, col_name: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT pg_catalog.pg_get_constraintdef(con.oid) AS def
        FROM pg_catalog.pg_constraint con
        JOIN pg_catalog.pg_class c ON c.oid = con.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public'
          AND c.relname = %s
          AND con.contype = 'c';
        """,
        (table_name,),
    ).fetchall()
    literals = []
    for r in rows:
        d = r["def"] or ""
        if re.search(rf"\b{re.escape(col_name)}\b", d):
            literals.extend(re.findall(r"'([^']+)'", d))
    return literals


def default_for_column(conn, table_name: str, col: dict, text_fallback: str = "standard"):
    cname = col["column_name"]
    dt = col["data_type"]

    if is_uuid_type(dt):
        return str(uuid.uuid4())
    if is_bool_type(dt):
        return False
    if is_int_type(dt):
        return 1
    if is_decimal_type(dt):
        return Decimal("10.00")
    if is_text_type(dt):
        literals = get_check_literals(conn, table_name, cname)
        if literals:
            return literals[0]
        return text_fallback
    return text_fallback


def get_or_create_parent(conn, ref_table: str, ref_col: str, med: dict):
    cols = get_columns(conn, ref_table)
    text_cols = [c["column_name"] for c in cols if is_text_type(c["data_type"])]
    lookup_col = next(
        (c for c in text_cols if any(k in c for k in ("name", "generic", "salt", "molecule", "title"))),
        text_cols[0] if text_cols else None,
    )
    if lookup_col:
        found = conn.execute(
            f"SELECT {ref_col} AS id FROM {ref_table} WHERE LOWER({lookup_col}) = LOWER(%s) LIMIT 1;",
            (med["generic"],),
        ).fetchone()
        if found:
            return found["id"]

    row = {}
    for col in cols:
        cname = col["column_name"]
        dt = col["data_type"]
        if cname == ref_col and not col["has_default"]:
            if is_uuid_type(dt):
                row[cname] = str(uuid.uuid4())
        elif cname == lookup_col:
            row[cname] = med["generic"]
        elif is_text_type(dt) and any(k in cname for k in ("strength", "dose")):
            row[cname] = med["strength"]
        elif is_text_type(dt) and any(k in cname for k in ("form", "type")):
            row[cname] = med["form"]
        elif col["required"]:
            row[cname] = default_for_column(conn, ref_table, col, text_fallback=med["generic"])

    if not row:
        existing = conn.execute(f"SELECT {ref_col} AS id FROM {ref_table} LIMIT 1;").fetchone()
        return existing["id"] if existing else None

    c_sql = ", ".join(row.keys())
    v_sql = ", ".join(["%s"] * len(row))
    res = conn.execute(
        f"INSERT INTO {ref_table} ({c_sql}) VALUES ({v_sql}) ON CONFLICT DO NOTHING RETURNING {ref_col} AS id;",
        tuple(row.values()),
    ).fetchone()
    if res:
        return res["id"]
    if lookup_col:
        found = conn.execute(
            f"SELECT {ref_col} AS id FROM {ref_table} WHERE LOWER({lookup_col}) = LOWER(%s) LIMIT 1;",
            (med["generic"],),
        ).fetchone()
        if found:
            return found["id"]
    existing = conn.execute(f"SELECT {ref_col} AS id FROM {ref_table} LIMIT 1;").fetchone()
    return existing["id"] if existing else None


def build_drug_row(conn, cols: list[dict], fks: dict[str, tuple[str, str]], med: dict) -> dict:
    row = {}
    unit_mrp = (med["mrp"] / Decimal(med["pack"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    for col in cols:
        cname = col["column_name"]
        dt = col["data_type"]
        req = col["required"]

        if cname in fks:
            ref_table, ref_col = fks[cname]
            row[cname] = get_or_create_parent(conn, ref_table, ref_col, med)
        elif cname == "id" and not col["has_default"]:
            if is_uuid_type(dt):
                row[cname] = str(uuid.uuid4())
        elif is_bool_type(dt):
            if "generic" in cname:
                row[cname] = False
            elif any(k in cname for k in ("rx", "prescription", "schedule")):
                row[cname] = med["rx"]
            elif any(k in cname for k in ("active", "verified", "enabled")):
                row[cname] = True
            elif req:
                row[cname] = False
        elif is_text_type(dt):
            if any(k in cname for k in ("brand", "drug_name", "medicine_name")) or cname == "name":
                row[cname] = med["brand"]
            elif any(k in cname for k in ("generic", "salt", "composition", "molecule", "active")):
                row[cname] = med["generic"]
            elif any(k in cname for k in ("strength", "dosage", "dose", "potency")):
                row[cname] = med["strength"]
            elif any(k in cname for k in ("form", "type", "category")):
                row[cname] = med["form"]
            elif any(k in cname for k in ("rx", "prescription", "schedule")):
                literals = get_check_literals(conn, "drugs_master", cname)
                row[cname] = literals[0] if literals else ("H" if med["rx"] else "OTC")
            elif req:
                row[cname] = default_for_column(conn, "drugs_master", col, text_fallback="standard")
        elif is_int_type(dt) or is_decimal_type(dt):
            if "unit" in cname and any(k in cname for k in ("price", "mrp", "cost")):
                row[cname] = unit_mrp
            elif any(k in cname for k in ("mrp", "price", "cost")):
                row[cname] = med["mrp"]
            elif any(k in cname for k in ("pack", "qty", "quantity", "units", "count")):
                row[cname] = med["pack"]
            elif req:
                row[cname] = default_for_column(conn, "drugs_master", col)
        elif req:
            row[cname] = default_for_column(conn, "drugs_master", col)

    return {k: v for k, v in row.items() if v is not None}


def main() -> None:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        sys.exit("ERROR: DATABASE_URL not found in .env")

    rng = random.Random(42)
    with psycopg.connect(db_url, row_factory=dict_row, prepare_threshold=None) as conn:
        drug_cols = get_columns(conn, "drugs_master")
        drug_fks = get_foreign_keys(conn, "drugs_master")
        name_col = next(
            (c["column_name"] for c in drug_cols if c["column_name"] in ("brand_name", "name", "drug_name")),
            next(c["column_name"] for c in drug_cols if is_text_type(c["data_type"])),
        )

        price_table = "pharmacy_prices" if get_columns(conn, "pharmacy_prices") else None
        price_cols = get_columns(conn, price_table) if price_table else []
        price_fks = get_foreign_keys(conn, price_table) if price_table else {}

        pharmacies = conn.execute("SELECT id FROM pharmacies;").fetchall()
        inserted_drugs = 0
        inserted_prices = 0

        for med in INDIAN_MEDICINES:
            exists = conn.execute(
                f"SELECT id FROM drugs_master WHERE LOWER({name_col}) = LOWER(%s) LIMIT 1;",
                (med["brand"],),
            ).fetchone()
            if exists:
                drug_id = exists["id"]
            else:
                row = build_drug_row(conn, drug_cols, drug_fks, med)
                cols_sql = ", ".join(row.keys())
                vals_sql = ", ".join(["%s"] * len(row))
                res = conn.execute(
                    f"INSERT INTO drugs_master ({cols_sql}) VALUES ({vals_sql}) ON CONFLICT DO NOTHING RETURNING id;",
                    tuple(row.values()),
                ).fetchone()
                if not res:
                    continue
                drug_id = res["id"]
                inserted_drugs += 1

            if price_table and price_cols:
                for ph in pharmacies:
                    if rng.random() > 0.80:
                        continue
                    discount = Decimal(str(rng.uniform(0.80, 0.95)))
                    selling_price = (med["mrp"] * discount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

                    p_row = {}
                    for col in price_cols:
                        cname = col["column_name"]
                        dt = col["data_type"]
                        req = col["required"]

                        if cname == "id" and not col["has_default"]:
                            if is_uuid_type(dt):
                                p_row[cname] = str(uuid.uuid4())
                        elif cname in price_fks and "drug" in cname:
                            p_row[cname] = drug_id
                        elif cname in price_fks and "pharmac" in cname:
                            p_row[cname] = ph["id"]
                        elif "drug" in cname and cname.endswith("id"):
                            p_row[cname] = drug_id
                        elif "pharmac" in cname and cname.endswith("id"):
                            p_row[cname] = ph["id"]
                        elif is_bool_type(dt):
                            p_row[cname] = True
                        elif is_text_type(dt):
                            literals = get_check_literals(conn, price_table, cname)
                            p_row[cname] = literals[0] if literals else "seed"
                        elif "price" in cname and (is_int_type(dt) or is_decimal_type(dt)):
                            p_row[cname] = selling_price
                        elif any(k in cname for k in ("stock", "qty", "quantity", "available")) and (is_int_type(dt) or is_decimal_type(dt)):
                            p_row[cname] = rng.randint(8, 60)
                        elif req:
                            p_row[cname] = default_for_column(conn, price_table, col, text_fallback="seed")

                    p_row = {k: v for k, v in p_row.items() if v is not None}
                    p_cols = ", ".join(p_row.keys())
                    p_vals = ", ".join(["%s"] * len(p_row))
                    cur_p = conn.execute(
                        f"INSERT INTO {price_table} ({p_cols}) VALUES ({p_vals}) ON CONFLICT DO NOTHING;",
                        tuple(p_row.values()),
                    )
                    inserted_prices += cur_p.rowcount

        conn.commit()
        total_drugs = conn.execute("SELECT COUNT(*) AS c FROM drugs_master;").fetchone()["c"]
        print(f"Seed complete! Added {inserted_drugs} new medicines (total drugs_master={total_drugs}) and {inserted_prices} pharmacy price rows.")


if __name__ == "__main__":
    main()
