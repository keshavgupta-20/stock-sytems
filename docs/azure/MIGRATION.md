# Moving the database and data to the database VM

The laptop stays the source of truth until the Azure copy is verified. Nothing is deleted
on the laptop. About 11 GB of data today.

## On the laptop

1. Stop the app (close `cli.py ui`, no job running).
2. Consistent backup and check reports:

   ```powershell
   python scripts\backup_sqlite.py --out backups\sectors_azure_migration.db --counts backups\before.json
   python scripts\verify_migration.py manifest --data data --out backups\data_manifest.json
   tar -czf backups\data.tgz data
   ```

3. Copy through a Bastion tunnel to the database VM's SSH port (two windows):

   ```powershell
   # window 1 (leave open)
   $id = az vm show -g rg-stocksectors-batch-cin -n stocksectors-batch-cin-database --query id -o tsv
   az network bastion tunnel --name stocksectors-batch-cin-bastion -g rg-stocksectors-batch-cin `
     --target-resource-id $id --resource-port 22 --port 2223

   # window 2
   $KEY = "$HOME\.ssh\stocksectors_azure"
   scp -i $KEY -P 2223 backups\sectors_azure_migration.db backups\before.json `
     backups\data_manifest.json backups\data.tgz stockadmin@127.0.0.1:/tmp/
   ```

## On the database VM

```bash
cd /srv/stocksectors/app
sudo systemctl stop stocksectors-api                     # if it is running
sudo install -o stocksectors -g stocksectors -m 0640 /tmp/sectors_azure_migration.db db/sectors.db
sudo tar -xzf /tmp/data.tgz -C /srv/stocksectors/app      # creates/overwrites data/
sudo chown -R stocksectors:stocksectors db data
sudo -u stocksectors /srv/stocksectors/venv/bin/python scripts/verify_migration.py db db/sectors.db --expect /tmp/before.json
sudo -u stocksectors /srv/stocksectors/venv/bin/python scripts/verify_migration.py data data --expect /tmp/data_manifest.json
rm /tmp/data.tgz /tmp/sectors_azure_migration.db
sudo systemctl start stocksectors-api
```

Both checks must print "identical" (exit code 0). The first start migrates the schema to
version 6 if needed (adds `ocr_tasks` with its `job_json` column, `processing_runs`,
`processing_run_events`; existing tables untouched).

## After the move

Do not run batches on the laptop and on Azure at the same time: there is one database.
Rename the laptop copy (`db\sectors.db` → `db\sectors.before-azure.db`) until you come
back ([RETURN_TO_LAPTOP.md](RETURN_TO_LAPTOP.md)).
