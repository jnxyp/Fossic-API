from typing import Dict
from sqlalchemy import PrimaryKeyConstraint, Table, Column, Integer, String, Text
from sqlmodel import Field, SQLModel, Session, col, select
from phpserialize import loads
import log

logger = log.get_logger(__name__)

class ForumTypeOption(SQLModel, table=True):
    __tablename__ = 'pre_forum_typeoption'  # type: ignore
    # primary key
    optionid: int = Field(primary_key=True)
    # other fields
    title: str
    identifier: str
    type: str
    rules: str
    protect: str = ''
    expiration: int = 0
    
    @classmethod
    def get_options(cls, session:Session, optionid:int) -> Dict[str, str]:
        statement = select(cls).where(col(cls.optionid) == optionid).limit(1)
        result = session.exec(statement).first()
        
        if result is None:
            raise ValueError(f"Option with id {optionid} not found")
        
        return cls.extract_choices_from_rules(result.rules)
    
    @staticmethod
    def extract_choices_from_rules(rules: str) -> Dict[str, str]:
        choices = {}
        if 'choices' in rules:
            obj = loads(rules.encode('utf-8'))
            if isinstance(obj, dict):
                choices_str = obj['choices'.encode('utf-8')].decode('utf-8')
                for row in choices_str.split('\r\n'):
                    parts = row.split('=')
                    if len(parts) > 2:
                        logger.warning(f"选项行含多个 '='，取首段为 key: {row!r}")
                    key, value = parts[0], parts[1] if len(parts) > 1 else ''
                    choices[key.strip()] = value.strip()
            else:
                raise ValueError(f"Invalid rules format")
        else:
            raise ValueError(f"No choices found in rules")
        return choices
    
    @classmethod
    def get_game_versions(cls, session:Session) -> Dict[str, str]:
        return cls.get_options(session, 9)
    
    @classmethod
    def get_mod_languages(cls, session:Session) -> Dict[str, str]:
        return cls.get_options(session, 29)
    
    @classmethod
    def get_mod_dependencies(cls, session:Session) -> Dict[str, str]:
        return cls.get_options(session, 19)
    
    @classmethod
    def get_mod_types(cls, session:Session) -> Dict[str, str]:
        return cls.get_options(session, 12)
    
    @classmethod
    def get_mod_safe_rm(cls, session:Session) -> Dict[str, str]:
        return cls.get_options(session, 13)

class ForumTypeVar(SQLModel, table=True):
    __tablename__ = 'pre_forum_typevar'  # type: ignore
    sortid: int = Field(primary_key=True)
    optionid: int = Field(primary_key=True)
    available: int


class ForumTypeOptionVar(SQLModel, table=True):
    __tablename__ = 'pre_forum_typeoptionvar' # type: ignore
    __table_args__ = (
        PrimaryKeyConstraint('sortid', 'tid', 'fid', 'optionid'),
    )
    # primary keys
    sortid:int
    tid:int = Field(foreign_key='pre_forum_thread.tid')
    fid:int
    optionid:int = Field(foreign_key='pre_forum_typeoption.optionid')
    # other fields
    expiration:int
    value:str
    
class ForumThread(SQLModel, table=True):
    __tablename__ = 'pre_forum_thread'  # type: ignore
    # primary key
    tid: int = Field(primary_key=True)
    # other fields
    fid: int
    sortid: int
    author: str
    authorid: int
    subject: str
    digest: int # 是否精华帖 0 否 1-3 精华1-3
    recommends: int # 推荐数
    heats: int
    views: int
    readperm: int = Field(default=0, sa_column=Column(Integer, server_default='0'))
    price: int = Field(default=0, sa_column=Column(Integer, server_default='0'))
    special: int = Field(default=0, sa_column=Column(Integer, server_default='0'))
    replies: int = Field(default=0, sa_column=Column(Integer, server_default='0'))
    posttableid: int = Field(default=0, sa_column=Column(Integer, server_default='0'))
    dateline: int = Field(default=0, sa_column=Column(Integer, server_default='0'))
    displayorder: int # 置顶帖 0 否 1-3 置顶1-3 删除 -1 审核 -2

class ForumAttachment(SQLModel, table=True):
    __tablename__ = 'pre_forum_attachment'  # type: ignore
    aid: int = Field(primary_key=True)
    tid: int
    pid: int
    downloads: int | None
    tableid: int = 0


# 表名只来自固定枚举，不使用请求或数据库字符串拼接 SQL。
ATTACHMENT_DETAILS = {
    shard: Table(f'pre_forum_attachment_{shard}', SQLModel.metadata,
                 Column('aid', Integer, primary_key=True), Column('tid', Integer),
                 Column('pid', Integer), Column('filename', String), Column('filesize', Integer), Column('isimage', Integer),
                 Column('dateline', Integer), Column('readperm', Integer, server_default='0'),
                 Column('price', Integer, server_default='0'))
    for shard in range(10)
}


# Discuz posttableid is an unsigned tinyint. Resolve only fixed, local table names.
POST_TABLES = {i: f'pre_forum_post_{i}' if i else 'pre_forum_post' for i in range(256)}


def post_table(shard: int):
    # Post shards are independent of the ten attachment shards.
    if type(shard) is not int or shard not in POST_TABLES:
        raise ValueError('Invalid post shard')
    name = POST_TABLES[shard]
    if name not in SQLModel.metadata.tables:
        Table(name, SQLModel.metadata, Column('pid', Integer, primary_key=True),
              Column('tid', Integer), Column('fid', Integer), Column('first', Integer),
              Column('invisible', Integer), Column('status', Integer, server_default='0'),
              Column('anonymous', Integer, server_default='0'), Column('message', Text, server_default=''))
    return SQLModel.metadata.tables[name]


FORUM_POST = post_table(0)
# Read only these three columns, including when the account has column-level grants.
MEMBER = Table('pre_common_member', SQLModel.metadata, Column('uid', Integer, primary_key=True),
               Column('username', String), Column('status', Integer))


if __name__ == "__main__":
    from db import get_session_sync
    # 使用上下文管理器确保 session 被正确关闭
    with get_session_sync() as session:
        # test ForumTypeOption
        options = ForumTypeOption.get_mod_types(session)
        print(options)
