static int upgradeStamp(sqlite3 *db) {
  const char *metadata = "run_event_metadata_0034";
  const char *catalog = "first_claim_catalog_0035";
  const char *team = "team_authorization_0036";
  const char *defaults = "graph_default_0037";
  const char *webhooks = "webhook_binding_0038";
  const char *artifacts = "artifact_reads_0039";
  const char *rotation = "state_rotation_fan_out_0050";
  const char *personal = "personal_publication_0049";
  const char *runtime = "runtime_foundations_0048";
  const char *patches = "attempt_patches_0047";
  const char *preferences = "judge_preferences_0046";
  const char *reviews = "run_reviews_0045";
  const char *traces = "attempt_traces_0044";
  const char *experiments = "team_experiments_0043";
  const char *evaluations = "team_evaluations_0042";
  const char *protection = "graph_protection_0041";
  const char *runs = "run_list_0040";
  sqlite3_stmt *statement = NULL;
  int stamp = 0;
  if (sqlite3_prepare_v2(db, "SELECT CASE WHEN octet_length(version_num)<=64 THEN version_num END "
      "FROM main.alembic_version WHERE EXISTS (SELECT 1 FROM main.sqlite_schema "
      "WHERE name='alembic_version' AND type='table' AND rootpage>0) LIMIT 2",
      -1, &statement, NULL) == SQLITE_OK &&
      sqlite3_step(statement) == SQLITE_ROW && sqlite3_column_type(statement, 0) == SQLITE_TEXT) {
    const unsigned char *value = sqlite3_column_text(statement, 0);
    int size = sqlite3_column_bytes(statement, 0);
    if (value && size == 4 && value[0] == '0' && value[1] == '0' &&
        value[2] >= '0' && value[2] <= '3' && value[3] >= '0' && value[3] <= '9') {
      int ordinal = (value[2] - '0') * 10 + (value[3] - '0');
      if (ordinal >= 1 && ordinal <= 33) stamp = ordinal;
    } else if (value && size == strlen(metadata) && !memcmp(value, metadata, size)) {
      stamp = 34;
    } else if (value && size == strlen(catalog) && !memcmp(value, catalog, size)) {
      stamp = 35;
    } else if (value && size == strlen(team) && !memcmp(value, team, size)) {
      stamp = 36;
    } else if (value && size == strlen(defaults) && !memcmp(value, defaults, size)) {
      stamp = 37;
    } else if (value && size == strlen(webhooks) && !memcmp(value, webhooks, size)) {
      stamp = 38;
    } else if (value && size == strlen(artifacts) && !memcmp(value, artifacts, size)) {
      stamp = 39;
    } else if (value && size == strlen(runs) && !memcmp(value, runs, size)) {
      stamp = 40;
    } else if (value && size == strlen(protection) && !memcmp(value, protection, size)) {
      stamp = 41;
    } else if (value && size == strlen(evaluations) && !memcmp(value, evaluations, size)) {
      stamp = 42;
    } else if (value && size == strlen(experiments) && !memcmp(value, experiments, size)) {
      stamp = 43;
    } else if (value && size == strlen(traces) && !memcmp(value, traces, size)) {
      stamp = 44;
    } else if (value && size == strlen(reviews) && !memcmp(value, reviews, size)) {
      stamp = 45;
    } else if (value && size == strlen(preferences) && !memcmp(value, preferences, size)) {
      stamp = 46;
    } else if (value && size == strlen(patches) && !memcmp(value, patches, size)) {
      stamp = 47;
    } else if (value && size == strlen(runtime) && !memcmp(value, runtime, size)) {
      stamp = 48;
    } else if (value && size == strlen(personal) && !memcmp(value, personal, size)) {
      stamp = 49;
    } else if (value && size == strlen(rotation) && !memcmp(value, rotation, size)) {
      stamp = 50;
    }
    if (sqlite3_step(statement) != SQLITE_DONE) stamp = 0;
  }
  return sqlite3_finalize(statement) == SQLITE_OK ? stamp : 0;
}

static int upgradeEmpty(sqlite3 *db) {
  sqlite3_stmt *query = NULL;
  int empty = sqlite3_prepare_v2(db,
    "SELECT NOT EXISTS (SELECT 1 FROM main.sqlite_schema)"
    " AND NOT EXISTS (SELECT 1 FROM temp.sqlite_schema)"
    " AND (SELECT application_id FROM pragma_application_id)=0"
    " AND (SELECT user_version FROM pragma_user_version)=0", -1, &query, NULL) == SQLITE_OK &&
    sqlite3_step(query) == SQLITE_ROW && sqlite3_column_int(query, 0) == 1;
  return sqlite3_finalize(query) == SQLITE_OK && empty;
}

static int upgradeFile(const char *name, struct stat *info) {
  int sidecar = koraDirectoryIo && koraDirectoryIo->boundPath &&
    strcmp(name, koraDirectoryIo->boundPath);
  if (sidecar ? koraScopedStat(koraDirectoryIo, name, info) : lstat(name, info))
    return errno == ENOENT ? 0 : -1;
  return S_ISREG(info->st_mode) && info->st_nlink == 1 ? 1 : -1;
}

static int upgradeCleanJournal(NativeDb *owner, Pager *pager, const struct stat *journal) {
  if (!journal) return 1;
  int flags = SQLITE_OPEN_MAIN_JOURNAL | SQLITE_OPEN_READONLY;
  owner->open.snapshotOnly = 1;
  int result = sqlite3OsOpen(pager->pVfs, pager->zJournal, pager->jfd, flags, &flags);
  unsigned char first = 0;
  if (result == SQLITE_OK) {
    result = sqlite3OsRead(pager->jfd, &first, 1, 0);
    sqlite3OsClose(pager->jfd);
  }
  owner->open.snapshotOnly = 0;
  return (result == SQLITE_OK || result == SQLITE_IOERR_SHORT_READ) && !first;
}

static int upgradeIdentity(const struct stat *left, const struct stat *right) {
  return left->st_dev == right->st_dev && left->st_ino == right->st_ino;
}

static int upgradeMain(Pager *pager, struct stat *info) {
  struct stat opened;
  unixFile *file = (unixFile *)pager->fd;
  return file->pMethod == &posixIoMethods && !fstat(file->h, &opened) &&
    upgradeFile(pager->zFilename, info) == 1 && upgradeIdentity(info, &opened);
}

static int upgradeApplication(const unsigned char *application) {
  return koraMainApplication(application) == KORA_MAIN_ORDINARY &&
    memcmp(application, "KCM1", 4) && memcmp(application, "KCJ1", 4);
}

static int upgradeHeader(int descriptor, const struct stat *info) {
  KoraMainKind kind = koraMainHeader(descriptor, info);
  if (!info->st_size) return kind == KORA_MAIN_EMPTY;
  unsigned char application[4];
  return kind == KORA_MAIN_ORDINARY &&
    pread(descriptor, application, sizeof(application), 68) == sizeof(application) &&
    upgradeApplication(application);
}

static int upgradeIndex(const WalIndexHdr *left, const WalIndexHdr *right) {
  return left->mxFrame == right->mxFrame && left->nPage == right->nPage &&
    !memcmp(left->aSalt, right->aSalt, sizeof(left->aSalt)) &&
    !memcmp(left->aFrameCksum, right->aFrameCksum, sizeof(left->aFrameCksum));
}

static int upgradeDetach(sqlite3 *db, Btree *tree, Pager *pager) {
  Wal *wal = pager->pWal;
  if (sqlite3_txn_state(db, "main") != SQLITE_TXN_NONE || tree->pBt->pPage1 ||
      tree->pBt->pCursor || db->nSchemaLock || sqlite3PcacheRefCount(pager->pPCache) ||
      pager->nMmapOut || pager->eState != PAGER_OPEN ||
      wal->readLock >= 0 || wal->writeLock || wal->ckptLock) return SQLITE_BUSY;
  int result = sqlite3WalClose(wal, db, 0, 0, NULL);
  pager->pWal = NULL;
  pagerFixMaplimit(pager);
  sqlite3PagerClearCache(pager);
  sqlite3ResetAllSchemasOfConnection(db);
  return result;
}

static int upgradeDurable(sqlite3 *db, int full, int fullfsync) {
  return (!full || db->aDb[0].safety_level == PAGER_SYNCHRONOUS_FULL) &&
    (!fullfsync || (db->flags & SQLITE_FullFSync));
}

static int upgradeBeginNative(NativeDb *owner, int full, int fullfsync, int preview,
                              int *reusable, int *currentHead) {
  sqlite3 *db = owner->connection;
  Btree *tree = db->aDb[0].pBt;
  Pager *pager = sqlite3BtreePager(tree);
  struct stat main, current, log, shm, journal;
  u64 originalFlags = db->flags;
  db->flags |= SQLITE_NoCkptOnClose;
  if (!upgradeMain(pager, &main) || !sqlite3_get_autocommit(db) || sqlite3_next_stmt(db, NULL))
    return SQLITE_AUTH;
  sqlite3_file *file = pager->fd;
  KoraUpgradeCheck check = {.file = file, .main = owner->main, .reading = 1};
  koraUpgradeCheck = &check;
  int result = SQLITE_OK, stamp = 0, hasWal = 0;
  WalIndexHdr expected = {0};
  int cold = pager->pWal == NULL;
  if (preview && !cold) result = SQLITE_AUTH;
  if (cold) {
    if (!(result = pagerLockDb(pager, SHARED_LOCK))) result = pagerExclusiveLock(pager);
    if (result == SQLITE_OK) {
      check.pinned = 1;
      char *shmName = sqlite3_mprintf("%s-shm", pager->zFilename);
      int shmExists = shmName ? upgradeFile(shmName, &shm) : -1;
      sqlite3_free(shmName);
      int walExists = upgradeFile(pager->zWal, &log);
      int journalExists = upgradeFile(pager->zJournal, &journal);
      if (journalExists == 1) check.journal = &journal;
      if (shmExists == 1) check.shm = &shm;
      if (walExists == 1) check.wal = &log;
      hasWal = check.wal && log.st_size;
      unsigned char mode[2] = {0};
      if (!upgradeMain(pager, &main) || !upgradeHeader(owner->main->descriptor, &main) ||
          shmExists < 0 || walExists < 0 || journalExists < 0 ||
          (!hasWal && check.shm) ||
          (!main.st_size && (check.wal || check.shm || check.journal)) ||
          !upgradeCleanJournal(owner, pager, check.journal) ||
          (main.st_size && (sqlite3OsRead(file, mode, sizeof(mode), 18) != SQLITE_OK ||
          mode[0] != mode[1] || (mode[0] != 2 && (mode[0] != 1 || hasWal)))))
        result = SQLITE_AUTH;
    }
    if (result == SQLITE_OK && hasWal) {
      sqlite3PagerLockingMode(pager, PAGER_LOCKINGMODE_EXCLUSIVE);
      owner->open.snapshotOnly = 1;
      result = sqlite3PagerOpenWal(pager, NULL);
      owner->open.snapshotOnly = 0;
      if (result == SQLITE_OK && (fstat(((unixFile *)pager->pWal->pWalFd)->h, &current) ||
          !upgradeIdentity(&log, &current))) result = SQLITE_AUTH;
    } else if (result == SQLITE_OK) {
      tree->pBt->btsFlags |= BTS_NO_WAL;
    }
  }
  if (result == SQLITE_OK) {
    result = sqlite3_exec(db, "BEGIN DEFERRED", NULL, NULL, NULL);
    if (result == SQLITE_OK) {
      stamp = main.st_size ? upgradeStamp(db) : -1;
      if (!stamp && cold && !check.wal && !check.shm && !check.journal && upgradeEmpty(db))
        stamp = -1;
      if (!stamp || (main.st_size && (!tree->pBt->pPage1 ||
          !upgradeApplication(tree->pBt->pPage1->aData + 68))))
        result = SQLITE_AUTH;
      if (cold && hasWal && result == SQLITE_OK) {
        Wal *view = pager->pWal;
        if (view->exclusiveMode != WAL_HEAPMEMORY_MODE || !(view->readOnly & WAL_RDONLY) ||
            view->readLock < 0 || !view->hdr.mxFrame || !view->hdr.nPage) result = SQLITE_AUTH;
        expected = view->hdr;
      }
    }
  }
  if (cold) {
    if (!sqlite3_get_autocommit(db)) {
      int settled = sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
      if (result == SQLITE_OK) result = settled;
    }
    tree->pBt->btsFlags &= ~BTS_NO_WAL;
    if (hasWal && pager->pWal && result == SQLITE_OK) {
      result = upgradeDetach(db, tree, pager);
      if (result == SQLITE_OK) sqlite3PagerLockingMode(pager, PAGER_LOCKINGMODE_NORMAL);
    }
    if (result == SQLITE_OK && (!upgradeMain(pager, &current) ||
        !upgradeIdentity(&main, &current) || (hasWal &&
        (upgradeFile(pager->zWal, &current) != 1 || !upgradeIdentity(&log, &current)))))
      result = SQLITE_AUTH;
    *currentHead = result == SQLITE_OK && stamp == 50;
    if (result == SQLITE_OK && !preview && !*currentHead) {
      check.reading = 0;
      result = sqlite3_exec(db, fullfsync ? "PRAGMA fullfsync=ON" : "PRAGMA fullfsync=OFF",
                            NULL, NULL, NULL);
      if (result == SQLITE_OK && full)
        result = sqlite3_exec(db, "PRAGMA synchronous=FULL", NULL, NULL, NULL);
      if (result == SQLITE_OK && hasWal) result = sqlite3PagerOpenWal(pager, NULL);
      if (result == SQLITE_OK) result = sqlite3_exec(db, "PRAGMA journal_mode=WAL", NULL, NULL, NULL);
      if (result == SQLITE_OK) result = sqlite3_exec(db, full ?
        "PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; BEGIN IMMEDIATE" :
        "PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON; BEGIN IMMEDIATE", NULL, NULL, NULL);
      if (result == SQLITE_OK && (!pager->pWal || pager->pWal->exclusiveMode != WAL_NORMAL_MODE ||
          (hasWal && !upgradeIndex(&expected, &pager->pWal->hdr)) ||
          (stamp < 0 ? !upgradeEmpty(db) : upgradeStamp(db) != stamp) || !upgradeDurable(db, full, fullfsync)))
        result = SQLITE_AUTH;
    }
  } else if (result == SQLITE_OK) {
    if (!upgradeDurable(db, full, fullfsync)) result = SQLITE_AUTH;
    if (result == SQLITE_OK) {
      check.reading = 0;
      result = sqlite3BtreeBeginTrans(tree, 1, NULL);
    }
  }
  koraUpgradeCheck = NULL;
  if (result != SQLITE_OK && !sqlite3_get_autocommit(db)) {
    int settled = sqlite3_exec(db, "ROLLBACK", NULL, NULL, NULL);
    if (settled != SQLITE_OK) result = settled;
  }
  if (check.pinned && !pager->exclusiveMode) {
    int unlocked = pagerUnlockDb(pager, pager->pWal ? SHARED_LOCK : NO_LOCK);
    if (result == SQLITE_OK) result = unlocked;
  }
  *reusable = !cold && result == SQLITE_AUTH && check.reading &&
    sqlite3_txn_state(db, "main") == SQLITE_TXN_NONE;
  if ((result == SQLITE_OK && !*currentHead) || *reusable)
    db->flags = (db->flags & ~SQLITE_NoCkptOnClose) | (originalFlags & SQLITE_NoCkptOnClose);
  return result;
}
