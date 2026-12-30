#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Spark CDC -> Iceberg DWD
========================

Architecture:
    S3 Raw Canal JSON
        |
        v
    Spark JSON Parser
        |
        v
    Deduplication
        |
        v
    Schema Reconciliation
        |
        v
    Iceberg MERGE INTO
        |
        v
    S3 Iceberg DWD

Requirements:
    Spark 4.3.x
    Compatible Apache Iceberg Runtime
    AWS Glue Catalog
    EC2 Instance Profile

Input:
    JSON Lines, one Canal event per line.

Important:
    1. source_sequence must represent a reliable per-table event order.
    2. Assumes full-row CDC images.
    3. DDL is managed by an external Schema Controller.
    4. Batch manifests and durable recovery are not implemented here.
"""

import argparse
import logging
import re
import sys

import yaml

from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pyspark.sql.window import Window

from pyspark.sql.types import (
    StringType,
    IntegerType,
    LongType,
    FloatType,
    DoubleType,
    BooleanType,
    DecimalType,
    DateType,
    TimestampType,
    BinaryType,
)

# ============================================================
# 1. Logging
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

logger = logging.getLogger("spark-cdc-dwd")

# ============================================================
# 2. Configuration
# ============================================================


def load_config(path):

  with open(path, "r") as f:
    return yaml.safe_load(f)


# ============================================================
# 3. Spark Session
# ============================================================


def create_spark(config):

  catalog = config["iceberg"]["catalog"]

  spark = (SparkSession.builder.appName(config["app"]["name"]).config(
      "spark.sql.extensions", "org.apache.iceberg.spark.extensions."
      "IcebergSparkSessionExtensions").config(
          f"spark.sql.catalog.{catalog}",
          "org.apache.iceberg.spark.SparkCatalog").config(
              f"spark.sql.catalog.{catalog}.catalog-impl",
              "org.apache.iceberg.aws.glue.GlueCatalog").config(
                  f"spark.sql.catalog.{catalog}.io-impl",
                  "org.apache.iceberg.aws.s3.S3FileIO").config(
                      f"spark.sql.catalog.{catalog}.warehouse",
                      config["storage"]["warehouse"]).config(
                          "spark.sql.adaptive.enabled", "true").
           config("spark.sql.adaptive.coalescePartitions.enabled",
                  "true").config(
                      "spark.sql.shuffle.partitions",
                      str(config["processing"]["shuffle_partitions"])).config(
                          "spark.sql.session.timeZone",
                          config["app"].get("timezone",
                                            "Asia/Singapore")).getOrCreate())

  spark.sparkContext.setLogLevel("WARN")

  return spark


# ============================================================
# 4. Read Raw CDC from S3
# ============================================================


def read_raw(spark, input_path):

  logger.info("Reading Raw CDC: %s", input_path)

  return (spark.read.option("mode", "FAILFAST").json(input_path))


# ============================================================
# 5. Parse Canal JSON
# ============================================================


def parse_canal(raw_df):

  required = {
      "database",
      "table",
      "type",
      "data",
      "isDdl",
  }

  missing = required - set(raw_df.columns)

  if missing:
    raise ValueError(f"Invalid Canal schema. Missing: {missing}")

  dml_df = raw_df.filter(F.coalesce(F.col("isDdl"), F.lit(False)) == False)

  dml_df = dml_df.filter(
      F.upper(F.col("type")).isin("INSERT", "UPDATE", "DELETE"))

  if "source_sequence" not in dml_df.columns:
    raise ValueError("source_sequence is required. "
                     "Provide a reliable source ordering field.")

  exploded = dml_df.select("database", "table", "type", "source_sequence",
                           "ts",
                           F.explode("data").alias("row_data"))

  result = exploded.select(
      "database", "table",
      F.upper(F.col("type")).alias("_op"),
      F.col("source_sequence").cast("long").alias("_source_sequence"),
      F.col("ts").cast("long").alias("_source_ts"), F.col("row_data.*"))

  result = result.withColumn("_is_deleted", F.col("_op") == "DELETE")

  return result.drop("_op")


# ============================================================
# 6. Identifier Validation
# ============================================================


def quote_identifier(name):

  return ("`" + name.replace("`", "``") + "`")


def validate_table_identifier(identifier):

  if not re.fullmatch(r"[A-Za-z0-9_]+"
                      r"\.[A-Za-z0-9_]+"
                      r"\.[A-Za-z0-9_]+", identifier):
    raise ValueError(f"Invalid Iceberg table identifier: {identifier}")

  return identifier


# ============================================================
# 7. Spark Type -> Iceberg SQL Type
# ============================================================


def spark_type_to_sql(data_type):

  if isinstance(data_type, StringType):
    return "STRING"

  if isinstance(data_type, IntegerType):
    return "INT"

  if isinstance(data_type, LongType):
    return "BIGINT"

  if isinstance(data_type, FloatType):
    return "FLOAT"

  if isinstance(data_type, DoubleType):
    return "DOUBLE"

  if isinstance(data_type, BooleanType):
    return "BOOLEAN"

  if isinstance(data_type, DecimalType):
    return (f"DECIMAL("
            f"{data_type.precision},"
            f"{data_type.scale})")

  if isinstance(data_type, DateType):
    return "DATE"

  if isinstance(data_type, TimestampType):
    return "TIMESTAMP"

  if isinstance(data_type, BinaryType):
    return "BINARY"

  raise ValueError(f"Unsupported type: {data_type}")


# ============================================================
# 8. Create Iceberg Table
# ============================================================


def ensure_table(spark, target, df, config):

  validate_table_identifier(target)

  definitions = []

  for field in df.schema.fields:

    definitions.append(f"{quote_identifier(field.name)} "
                       f"{spark_type_to_sql(field.dataType)}")

  columns_sql = ", ".join(definitions)

  target_size = config["iceberg"]["target_file_size_bytes"]

  sql = f"""
    CREATE TABLE IF NOT EXISTS {target} (
        {columns_sql}
    )
    USING iceberg
    TBLPROPERTIES (
        'format-version' = '2',
        'write.format.default' = 'parquet',
        'write.parquet.compression-codec' = 'zstd',
        'write.target-file-size-bytes' = '{target_size}',
        'write.distribution-mode' = 'hash'
    )
    """

  spark.sql(sql)

  logger.info("Target table ensured: %s", target)


# ============================================================
# 9. Schema Reconciliation
# ============================================================


def reconcile_schema(spark, target, source_df):

  target_schema = spark.table(target).schema

  existing = {
      field.name.lower(): field.dataType
      for field in target_schema.fields
  }

  new_columns = []

  for field in source_df.schema.fields:

    name = field.name

    if name.lower() not in existing:

      if name.startswith("_"):
        raise ValueError(f"Unexpected new system column: {name}")

      sql_type = spark_type_to_sql(field.dataType)

      new_columns.append(f"{quote_identifier(name)} {sql_type}")

  if new_columns:

    sql = (f"ALTER TABLE {target} "
           f"ADD COLUMNS ({', '.join(new_columns)})")

    spark.sql(sql)

    logger.info("Schema evolved: %s", new_columns)

  # Refresh target schema after evolution.
  updated_schema = spark.table(target).schema

  target_types = {
      field.name.lower(): field.dataType
      for field in updated_schema.fields
  }

  for field in source_df.schema.fields:

    name = field.name.lower()

    if name not in target_types:
      continue

    if field.dataType != target_types[name]:

      raise ValueError(f"Schema mismatch: {field.name}, "
                       f"source={field.dataType}, "
                       f"target={target_types[name]}")


# ============================================================
# 10. Deduplication
# ============================================================


def deduplicate(df, primary_keys):

  if not primary_keys:
    raise ValueError("Primary keys are required")

  for key in primary_keys:

    if key not in df.columns:
      raise ValueError(f"Primary key missing: {key}")

  if "_source_sequence" not in df.columns:
    raise ValueError("Missing source sequence")

  # Fail on duplicate ordering values for the same key.
  # Do not silently choose an arbitrary CDC event.
  duplicates = (df.groupBy(
      *primary_keys,
      "_source_sequence").count().filter(F.col("count") > 1).limit(1).count())

  if duplicates:
    raise ValueError("Duplicate source_sequence for the same primary key. "
                     "A deterministic event ordering field is required.")

  window = (Window.partitionBy(*primary_keys).orderBy(
      F.col("_source_sequence").desc()))

  return (df.withColumn(
      "_rn",
      F.row_number().over(window)).filter(F.col("_rn") == 1).drop("_rn"))


# ============================================================
# 11. Align Source Schema to Target Schema
# ============================================================


def align_source_schema(spark, target, source_df):

  target_schema = spark.table(target).schema

  source_fields = {name.lower(): name for name in source_df.columns}

  expressions = []

  for field in target_schema.fields:

    source_name = source_fields.get(field.name.lower())

    if source_name is None:

      if not field.nullable:
        raise ValueError(f"Missing required target field: {field.name}")

      expressions.append(F.lit(None).cast(field.dataType).alias(field.name))

    else:

      expressions.append(
          F.col(quote_identifier(source_name)).cast(field.dataType).alias(
              field.name))

  return source_df.select(*expressions)


# ============================================================
# 12. Iceberg MERGE INTO
# ============================================================


def merge_into_iceberg(spark, target, source_df, primary_keys):

  validate_table_identifier(target)

  if not primary_keys:
    raise ValueError("Primary keys are required")

  if source_df.limit(1).count() == 0:
    logger.info("No records to merge: %s", target)
    return

  for key in primary_keys:

    if key not in source_df.columns:
      raise ValueError(f"Missing primary key: {key}")

    if source_df.filter(F.col(key).isNull()).limit(1).count():

      raise ValueError(f"NULL primary key detected: {key}")

  source_df = align_source_schema(spark, target, source_df)

  # Temp view name is constant because jobs are sequential
  # within this example.
  source_df.createOrReplaceTempView("cdc_merge_source")

  target_columns = [field.name for field in spark.table(target).schema.fields]

  # Ensure control columns exist.
  required_control = {"_is_deleted", "_source_sequence", "_source_ts"}

  if not required_control.issubset(set(target_columns)):
    raise ValueError("Target table missing CDC control columns")

  # Match on business primary keys.
  on_clause = " AND ".join([
      f"t.{quote_identifier(key)} = "
      f"s.{quote_identifier(key)}" for key in primary_keys
  ])

  # Never overwrite business primary keys.
  update_assignments = ", ".join([
      f"t.{quote_identifier(name)} = "
      f"s.{quote_identifier(name)}" for name in target_columns
      if name not in primary_keys
  ])

  insert_columns = ", ".join(
      quote_identifier(name) for name in target_columns)

  insert_values = ", ".join(f"s.{quote_identifier(name)}"
                            for name in target_columns)

  sql = f"""
    MERGE INTO {target} AS t

    USING cdc_merge_source AS s

    ON {on_clause}

    WHEN MATCHED
      AND s.`_source_sequence` > t.`_source_sequence`

    THEN UPDATE SET
      {update_assignments}

    WHEN NOT MATCHED

    THEN INSERT ({insert_columns})
    VALUES ({insert_values})
    """

  logger.info("Executing MERGE: %s", target)

  spark.sql(sql)

  logger.info("MERGE completed: %s", target)


# ============================================================
# 13. Process One Table
# ============================================================


def process_table(spark, parsed_df, table_config, config):

  database = table_config["database"]
  table_name = table_config["table"]

  target = validate_table_identifier(table_config["target"])

  primary_keys = table_config["primary_keys"]

  logger.info("Processing %s.%s", database, table_name)

  # Route events to this source table.
  table_df = parsed_df.filter((F.col("database") == database)
                              & (F.col("table") == table_name))

  table_df = table_df.drop("database", "table")

  # Skip empty input.
  if table_df.limit(1).count() == 0:

    logger.info("No records for %s", target)
    return

  # Validate required control columns.
  required = {"_is_deleted", "_source_sequence", "_source_ts"}

  if not required.issubset(set(table_df.columns)):
    raise ValueError(f"Missing CDC control fields: "
                     f"{required - set(table_df.columns)}")

  # Deduplicate this batch.
  table_df = deduplicate(table_df, primary_keys)

  # Create target table if it does not exist.
  ensure_table(spark, target, table_df, config)

  # Schema Evolution.
  reconcile_schema(spark, target, table_df)

  # MERGE.
  merge_into_iceberg(spark, target, table_df, primary_keys)

  logger.info("Table completed: %s", target)


# ============================================================
# 14. Iceberg Maintenance
# ============================================================


def compact_table(spark, target, target_file_size):

  validate_table_identifier(target)

  parts = target.split(".")

  namespace = ".".join(parts[:-1])
  table_name = parts[-1]

  sql = f"""
    CALL glue_catalog.system.rewrite_data_files(
        table => '{namespace}.{table_name}',
        strategy => 'binpack',
        options => map(
            'target-file-size-bytes',
            '{int(target_file_size)}'
        )
    )
    """

  logger.info("Starting compaction: %s", target)

  spark.sql(sql)

  logger.info("Compaction completed: %s", target)


def expire_snapshots(spark, target, retain_last=10):

  validate_table_identifier(target)

  namespace, table_name = target.rsplit(".", 1)

  sql = f"""
    CALL glue_catalog.system.expire_snapshots(
        table => '{namespace}.{table_name}',
        retain_last => {int(retain_last)}
    )
    """

  spark.sql(sql)

  logger.info("Snapshot cleanup completed: %s", target)


# ============================================================
# 15. Main
# ============================================================


def main():

  parser = argparse.ArgumentParser(description="Spark CDC to Iceberg DWD")

  parser.add_argument("--config", default="conf/application.yaml")

  parser.add_argument("--input", required=True)

  parser.add_argument("--maintenance", action="store_true")

  args = parser.parse_args()

  config = load_config(args.config)

  spark = create_spark(config)

  failed_tables = []

  try:

    if args.maintenance:

      for table_config in config["tables"]:

        target = table_config["target"]

        try:

          compact_table(spark, target,
                        config["iceberg"]["target_file_size_bytes"])

          expire_snapshots(spark, target,
                           config["maintenance"]["retain_last"])

        except Exception as exc:

          logger.exception("Maintenance failed: %s", target)

          failed_tables.append(target)

    else:

      # Read S3 Raw.
      raw_df = read_raw(spark, args.input)

      # Parse Canal JSON.
      parsed_df = parse_canal(raw_df)

      # Process configured tables.
      for table_config in config["tables"]:

        target = table_config["target"]

        try:

          process_table(spark, parsed_df, table_config, config)

        except Exception as exc:

          logger.exception("Processing failed: %s", target)

          failed_tables.append(target)

    if failed_tables:

      raise RuntimeError(f"Failed tables: {failed_tables}")

    logger.info("Job completed successfully")

  finally:

    spark.stop()


if __name__ == "__main__":

  main()
