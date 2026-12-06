# Sourced by the mysql image's entrypoint at legacy-mysql's first start (compose.import.yaml):
# loads the old apps' final dumps into databases named as they were. A dump that is not there
# is skipped, so either part can be imported alone.
load() {
    database=$1
    file=$2
    if [ -f "$file" ]; then
        echo "import-mysql: loading $file into $database"
        docker_process_sql --database=mysql <<SQL
CREATE DATABASE \`$database\` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
SQL
        gunzip -c "$file" | docker_process_sql --database="$database"
    else
        echo "import-mysql: no $file, skipped"
    fi
}

load social_media_posting /import/posting.sql.gz
load cypher_metrics /import/metrics.sql.gz
