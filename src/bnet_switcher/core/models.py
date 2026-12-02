from dataclasses import asdict, dataclass, field
from typing import Optional
import uuid


@dataclass
class Account:
    id: str
    nickname: str
    email: str
    encrypted_password: Optional[str] = None
    tags: list[str] = field(default_factory=list)
    memo: str = ""
    favorite: bool = False
    last_login_at: Optional[str] = None
    has_session: bool = False
    session_updated_at: Optional[str] = None
    battletag: str = ""
    excluded: bool = False

    @classmethod
    def create(cls, nickname, email, **kwargs):
        return cls(str(uuid.uuid4()), nickname, email, **kwargs)

    def to_dict(self):
        return asdict(self)


@dataclass
class AppSettings:
    bnet_install_dir: str = ""
    auto_backup_active_session: bool = True
    login_timeout_sec: int = 25
    keep_logged_in: bool = True
    last_active_account_id: Optional[str] = None
    spreadsheet_path: str = ""
    spreadsheet_sheet: str = ""
    spreadsheet_encrypted_password: Optional[str] = None
    spreadsheet_has_header: bool = True
    spreadsheet_col_email: int = -1
    spreadsheet_col_password: int = -1
    spreadsheet_col_nickname: int = -1
    spreadsheet_col_tags: int = -1
    spreadsheet_col_memo: int = -1
    spreadsheet_auto_sync_on_start: bool = False
    spreadsheet_update_existing: bool = True
    spreadsheet_col_battletag: int = -1
    mask_emails: bool = True
