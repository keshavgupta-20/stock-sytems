# Returning to the laptop

Do this before the free trial ends: after that the VMs and the data disk are disabled.

1. On the database VM: finish or drain OCR (`stocksectors ocr status`), then stop the API:
   `sudo systemctl stop stocksectors-api`.
2. Consistent backup and reports:

   ```bash
   cd /srv/stocksectors/app
   sudo -u stocksectors /srv/stocksectors/venv/bin/python scripts/backup_sqlite.py \
     --out /srv/stocksectors/backups/sectors_return.db --counts /srv/stocksectors/backups/return.json
   sudo -u stocksectors /srv/stocksectors/venv/bin/python scripts/verify_migration.py manifest \
     --data data --out /srv/stocksectors/backups/return_manifest.json
   sudo tar -czf /tmp/data_return.tgz data && sudo cp /srv/stocksectors/backups/{sectors_return.db,return.json,return_manifest.json} /tmp/ && sudo chmod a+r /tmp/*return*
   ```

3. On the laptop, open the Bastion tunnel to the database VM (MIGRATION.md step 3) and:

   ```powershell
   $src = "sectors_return.db", "return.json", "return_manifest.json", "data_return.tgz" |
     ForEach-Object { "stockadmin@127.0.0.1:/tmp/$_" }
   scp -i $KEY -P 2223 @src backups\
   ```

4. Keep the old copy (`db\sectors.before-azure.db`), move the old `data` aside, then put
   the new database at `db\sectors.db`, unpack `tar -xzf backups\data_return.tgz`, and check:

   ```powershell
   python scripts\verify_migration.py db db\sectors.db --expect backups\return.json
   python scripts\verify_migration.py data data --expect backups\return_manifest.json
   ```

5. Keep `ocr.backend: local` and `azure.role: single` in config.yaml (the defaults):
   Tesseract runs on the laptop again. `ocr_tasks` rows are history only; cached OCR pages
   are reused.
6. Deallocate the VMs. Deleting the Azure environment is a separate decision (see
   infra/terraform/README.md, "Removing protected resources").
