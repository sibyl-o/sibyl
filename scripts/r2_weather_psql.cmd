docker exec -i sibyl-db-1 psql -U sibyl -d sibyl -X -q --csv -v ON_ERROR_STOP=1 -c 'SET default_transaction_read_only = on' -f -
