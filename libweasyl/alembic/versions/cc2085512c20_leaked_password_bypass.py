"""Add leaked password bypass feature
"""

# revision identifiers, used by Alembic.
revision = 'cc2085512c20'
down_revision = 'abac1922735d'

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

def upgrade():
    op.create_table('ecc_auth_permits',
    sa.Column('userid', sa.Integer(), nullable=False),
    sa.Column('key_sha256', postgresql.BYTEA(), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('used', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.ForeignKeyConstraint(['userid'], ['login.userid'], name='ecc_auth_permits_userid_fkey', ondelete='CASCADE', deferrable=True),
    sa.PrimaryKeyConstraint('userid'),
    sa.UniqueConstraint('key_sha256')
    )


def downgrade():
    op.drop_table('ecc_auth_permits')
