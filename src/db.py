from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY, insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio.engine import AsyncConnection
from sqlalchemy.orm import aliased
from sqlalchemy.sql import Executable, asc, desc, func

from src.enums import (
    ProfileStatus,
    SkillAliasStatus,
    SkillLexiconStatus,
    VacancyStatus,
)
from src.models import (
    Profile,
    ProfileSkill,
    SkillAlias,
    SkillLexicon,
    VacanciesActivity,
    Vacancy,
    VacancyChunk,
    VacancyExtract,
    VacancySkill,
)
from src.types import (
    DataDict,
    HybridSearchSchema,
    LexiconSkill,
    ParamsSchema,
    ScoringProfile,
)

TOKEN_RE = r'[a-z0-9]+(?:[+#]+|\.[a-z0-9]+|-[a-z0-9]+)*'  # noqa: S105


async def select_all(conn: AsyncConnection, stmt: Executable) -> Sequence[RowMapping]:
    return (await conn.execute(stmt)).mappings().all()


async def select_one(conn: AsyncConnection, stmt: Executable) -> RowMapping | None:
    return (await conn.execute(stmt)).mappings().one_or_none()


async def insert_and_reactivate_vacancies(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> list[str]:
    rows = await select_all(
        conn,
        stmt=(
            insert(Vacancy)
            .values(data)
            .on_conflict_do_update(
                index_elements=[Vacancy.source, Vacancy.external_id],
                set_={'status': VacancyStatus.pending, 'date_last_seen': None},
                where=(Vacancy.status == VacancyStatus.inactive),
            )
            .returning(Vacancy.id)
        ),
    )

    return [row['id'] for row in rows]


async def insert_vacancies_activity(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    stmt = (
        insert(VacanciesActivity)
        .values(data)
        .on_conflict_do_nothing(
            index_elements=['vacancy_id'], index_where=sa.text('date_ended IS NULL')
        )
    )
    await conn.execute(stmt)


async def update_vacancy(conn: AsyncConnection, vacancy_id: str, data: DataDict) -> None:
    stmt = sa.update(Vacancy).values(data).where(Vacancy.id == vacancy_id)
    await conn.execute(stmt)


async def close_vacancies_activity(
    conn: AsyncConnection, vacancy_id: str, date_ended: datetime
) -> None:
    await conn.execute(
        statement=(
            sa.update(VacanciesActivity)
            .values(date_ended=date_ended)
            .where(
                VacanciesActivity.vacancy_id == vacancy_id,
                VacanciesActivity.date_ended.is_(None),
            )
        )
    )


async def select_vacancy_for_extract(
    conn: AsyncConnection, vacancy_id: str
) -> RowMapping | None:
    return await select_one(
        conn,
        stmt=(
            sa.select(
                Vacancy.title, Vacancy.category, Vacancy.experience, Vacancy.description
            ).where(Vacancy.id == vacancy_id)
        ),
    )


async def select_vacancy_for_parse(
    conn: AsyncConnection, vacancy_id: str
) -> RowMapping | None:
    return await select_one(
        conn,
        stmt=(
            sa.select(
                Vacancy.id,
                Vacancy.url,
                Vacancy.params_hash,
                Vacancy.description_hash,
            ).where(Vacancy.id == vacancy_id)
        ),
    )


async def select_vacancy_extract_info(
    conn: AsyncConnection, vacancy_id: str
) -> RowMapping | None:
    return await select_one(
        conn,
        stmt=(
            sa.select(
                VacancyExtract.prompt_version,
                sa.func.count(VacancySkill.id).label('skill_count'),
            )
            .select_from(
                VacancyExtract.__table__.join(
                    VacancySkill,
                    VacancyExtract.vacancy_id == VacancySkill.vacancy_id,
                    isouter=True,
                )
            )
            .where(VacancyExtract.vacancy_id == vacancy_id)
            .group_by(VacancyExtract.vacancy_id)
        ),
    )


async def select_vacancy_extract_response(
    conn: AsyncConnection, vacancy_id: str
) -> str | None:
    row = await select_one(
        conn,
        stmt=(
            sa.select(VacancyExtract.raw_response).where(
                VacancyExtract.vacancy_id == vacancy_id
            )
        ),
    )

    return row['raw_response'] if row else None


async def select_vacancies_to_process(
    conn: AsyncConnection, time_from: timedelta, status: VacancyStatus | None
) -> Sequence[RowMapping]:
    busy = sa.exists(
        sa.text(
            """
            FROM procrastinate_jobs
            WHERE queueing_lock = vacancies.id::text
              AND status IN (
                  'todo'::procrastinate_job_status,
                  'doing'::procrastinate_job_status
              )
            """
        )
    )

    if status:
        status_stmt = Vacancy.status == status
    else:
        status_stmt = Vacancy.status.in_((VacancyStatus.pending, VacancyStatus.active))

    stmt = (
        sa.select(Vacancy.id)
        .where(
            sa.or_(
                Vacancy.date_last_seen.is_(None),
                Vacancy.date_last_seen < func.now() - time_from,
            ),
            status_stmt,
            ~busy,
        )
        .order_by(Vacancy.date_last_seen)
        # .limit(1)
    )

    return await select_all(conn, stmt)


async def select_vacancies(
    conn: AsyncConnection, params: ParamsSchema
) -> tuple[int, Sequence[RowMapping]]:
    _order = desc if params.order == 2 else asc

    filters: list[sa.ColumnElement[bool]] = []
    if params.categories:
        filters.append(Vacancy.category.in_(params.categories))

    if params.exp:
        filters.append(Vacancy.experience <= params.exp * 12.0)

    if params.salary_min:
        filters.append(
            sa.or_(
                Vacancy.salary_min >= params.salary_min, Vacancy.salary_level.isnot(None)
            )
        )

    if params.eng_lvl:
        filters.append(Vacancy.english_level <= params.eng_lvl)

    c_date_started: sa.SQLColumnExpression[datetime]
    if params.active_only:
        _from = Vacancy.__table__.join(
            VacanciesActivity,
            sa.and_(
                Vacancy.id == VacanciesActivity.vacancy_id,
                VacanciesActivity.date_ended.is_(None),
            ),
        )
        c_date_started = VacanciesActivity.date_started
    else:
        lat = (
            sa.select(VacanciesActivity.date_started)
            .where(Vacancy.id == VacanciesActivity.vacancy_id)
            .order_by(_order(VacanciesActivity.date_started))
            .limit(1)
            .lateral()
        )
        _from = Vacancy.__table__.join(lat, sa.true())
        c_date_started = lat.c.date_started

    total_count = await conn.scalar(
        sa.select(func.count()).select_from(_from).where(*filters)
    )

    if not total_count:
        return 0, []

    stmt = (
        sa.select(
            Vacancy.id,
            Vacancy.source,
            Vacancy.category,
            Vacancy.company,
            Vacancy.title,
            Vacancy.url,
            Vacancy.location_str,
            Vacancy.salary_min,
            Vacancy.salary_max,
            Vacancy.salary_level,
            Vacancy.experience,
            Vacancy.status,
            c_date_started,
            # func.count().over().label('count'),
        )
        .select_from(_from)
        .where(*filters)
        .order_by(_order(c_date_started))
        .offset(params.offset)
        .limit(params.limit + 1)
    )

    return total_count, await select_all(conn, stmt)


async def select_vacancy_skill_matches(
    conn: AsyncConnection,
    profile: ScoringProfile,
    similarity_threshold: float,
) -> Sequence[RowMapping]:

    _from = Vacancy.__table__
    filters = [Vacancy.status == VacancyStatus.active]

    if profile.job_families:
        filters.append(VacancyExtract.job_family.in_(profile.job_families))
        _from = _from.join(VacancyExtract, VacancyExtract.vacancy_id == Vacancy.id)

    if profile.experience:
        filters.append(
            sa.or_(
                Vacancy.experience.is_(None),
                Vacancy.experience <= profile.experience,
            )
        )
    if profile.english_level:
        filters.append(
            sa.or_(
                Vacancy.english_level.is_(None),
                Vacancy.english_level <= profile.english_level,
            )
        )

    filtered_vacancies = (
        sa.select(Vacancy.id).select_from(_from).where(*filters).cte('filtered_vacancies')
    )
    required_skill_names = (
        sa.select(VacancySkill.skill_name)
        .select_from(filtered_vacancies)
        .join(VacancySkill, VacancySkill.vacancy_id == filtered_vacancies.c.id)
        .distinct()
        .cte('required_skill_names')
    )
    required_skills = (
        sa.select(
            required_skill_names.c.skill_name,
            SkillLexicon.expanded_vector,
        )
        .select_from(required_skill_names)
        .join(
            SkillLexicon,
            SkillLexicon.skill_name == required_skill_names.c.skill_name,
        )
        .cte('required_skills')
    )

    user_vectors = (
        sa.select(
            ProfileSkill.skill_name,
            ProfileSkill.depth,
            SkillLexicon.expanded_vector,
        )
        .select_from(ProfileSkill)
        .join(
            SkillLexicon,
            sa.and_(
                ProfileSkill.profile_id == profile.id,
                SkillLexicon.skill_name == ProfileSkill.skill_name,
            ),
        )
        .cte('user_vectors')
        .prefix_with('MATERIALIZED')
    )

    similarity = sa.case(
        (
            required_skills.c.skill_name == user_vectors.c.skill_name,
            1.0,
        ),
        else_=(
            1.0
            - required_skills.c.expanded_vector.cosine_distance(
                user_vectors.c.expanded_vector
            )
        ),
    )
    best_match = (
        sa.select(
            user_vectors.c.skill_name,
            user_vectors.c.depth,
            similarity.label('similarity'),
        )
        .order_by(similarity.desc().nulls_last())
        .limit(1)
        .lateral('best_skill_match')
    )
    skill_matches = (
        sa.select(
            required_skills.c.skill_name,
            best_match.c.skill_name.label('user_skill_name'),
            best_match.c.depth.label('user_depth'),
            best_match.c.similarity,
        )
        .select_from(required_skills)
        .join(best_match, sa.true())
        .where(best_match.c.similarity >= similarity_threshold)
        .cte('skill_matches')
    )

    skill_totals = (
        sa.select(
            VacancySkill.vacancy_id,
            func.sum(VacancySkill.importance).label('total_importance'),
        )
        .select_from(filtered_vacancies)
        .join(VacancySkill, VacancySkill.vacancy_id == filtered_vacancies.c.id)
        .group_by(VacancySkill.vacancy_id)
        .cte('skill_totals')
    )

    stmt = (
        sa.select(
            VacancySkill.vacancy_id.label('id'),
            VacancySkill.depth.label('required_depth'),
            VacancySkill.importance,
            skill_totals.c.total_importance,
            # skill_matches.c.skill_name,
            # skill_matches.c.user_skill_name,
            skill_matches.c.user_depth,
            skill_matches.c.similarity,
        )
        .select_from(filtered_vacancies)
        .join(VacancySkill, VacancySkill.vacancy_id == filtered_vacancies.c.id)
        .join(skill_matches, skill_matches.c.skill_name == VacancySkill.skill_name)
        .join(skill_totals, skill_totals.c.vacancy_id == filtered_vacancies.c.id)
    )

    return await select_all(conn, stmt)


async def select_total_importance_percentile(
    conn: AsyncConnection, percentile: float, profile: ScoringProfile
) -> float | None:
    filters = []
    if profile.job_families:
        filters.append(VacancyExtract.job_family.in_(profile.job_families))

    importance_sum = (
        sa.select(VacancySkill.vacancy_id, func.sum(VacancySkill.importance).label('sum'))
        .select_from(VacancyExtract)
        .join(VacancySkill, VacancySkill.vacancy_id == VacancyExtract.vacancy_id)
        .where(*filters)
        .group_by(VacancySkill.vacancy_id)
        .cte('importance_sum')
    )
    res = await select_one(
        conn,
        stmt=sa.select(
            func.percentile_cont(percentile)
            .within_group(importance_sum.c.sum)
            .label('sum_percentile')
        ),
    )
    if not res:
        return None

    value = res['sum_percentile']
    if value is None:
        return None
    return float(value)


async def select_vacancies_by_ids(
    conn: AsyncConnection, ids: Sequence[str]
) -> Sequence[RowMapping]:
    stmt = sa.select(
        Vacancy.id,
        Vacancy.source,
        Vacancy.category,
        Vacancy.company,
        Vacancy.title,
        Vacancy.url,
        Vacancy.location_str,
        Vacancy.salary_min,
        Vacancy.salary_max,
        Vacancy.salary_level,
        Vacancy.experience,
        Vacancy.english_level,
        Vacancy.status,
    ).where(Vacancy.id.in_(ids))

    return await select_all(conn, stmt)


async def insert_vacancy_extract(conn: AsyncConnection, data: DataDict) -> None:
    await conn.execute(statement=(insert(VacancyExtract).values(data)))


async def delete_vacancy_extract(conn: AsyncConnection, vacancy_id: str) -> None:
    """
    Also removes all vacancy skills.
    vacancy_skills.vacancy_id -> vacancy_extract.vacancy_id
    """
    await conn.execute(
        statement=(
            sa.delete(VacancyExtract).where(VacancyExtract.vacancy_id == vacancy_id)
        )
    )


async def select_skill_resolutions(
    conn: AsyncConnection, data: Sequence[str]
) -> dict[str, str | None]:
    """
    Returns the known ones: normalized name -> skill_lexicon name,
    None if the name was rejected earlier.
    """
    if not data:
        return {}

    q = (
        sa.values(sa.column('s_norm', sa.Text), name='q')
        .data([(norm,) for norm in data])
        .cte('q')
    )

    rows = await select_all(
        conn,
        stmt=(
            sa.select(
                q.c.s_norm,
                # a rejected alias has no skill_name
                func.coalesce(SkillLexicon.skill_name, SkillAlias.skill_name).label(
                    'skill_name'
                ),
            )
            .select_from(q)
            .outerjoin(SkillLexicon, SkillLexicon.skill_name_norm == q.c.s_norm)
            .outerjoin(SkillAlias, SkillAlias.alias_name_norm == q.c.s_norm)
            .where(
                sa.or_(
                    SkillLexicon.skill_name.isnot(None),
                    SkillAlias.alias_name_norm.isnot(None),
                )
            )
        ),
    )
    return {row['s_norm']: row['skill_name'] for row in rows}


async def select_skill_lexicon_matches(
    conn: AsyncConnection, data: Sequence[str], *, similarity: float = 0.75
) -> Sequence[RowMapping]:
    if not data:
        return []

    q = (
        sa.values(sa.column('s_norm', sa.Text), name='q')
        .data([(name,) for name in data])
        .cte('q')
    )

    sl_n = SkillLexicon.skill_name_norm

    same_stems = func.to_tsvector('english', sl_n) == func.to_tsvector(
        'english', q.c.s_norm
    )
    trgm_similar = func.similarity(sl_n, q.c.s_norm)
    # pg_trgm and to_tsvector drop '+'/'#', so fuzzy-match only plain names
    has_mark = sl_n.op('~')('[+#]') | q.c.s_norm.op('~')('[+#]')

    lat = (
        sa.select(SkillLexicon.skill_name)
        .where(
            SkillLexicon.status.is_(None),
            ~has_mark,
            same_stems,
            trgm_similar >= similarity,
        )
        .order_by(trgm_similar.desc())
        .limit(1)
        .lateral()
    )

    return await select_all(
        conn,
        stmt=sa.select(q.c.s_norm, lat.c.skill_name).select_from(q).join(lat, sa.true()),
    )


async def insert_skill_lexicon(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    if not data:
        return

    await conn.execute(
        statement=(
            insert(SkillLexicon)
            .values(data)
            # several workers can insert the same skill at the same time
            .on_conflict_do_nothing()
        ),
    )


async def insert_skill_alias(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    if not data:
        return

    await conn.execute(
        statement=(
            insert(SkillAlias)
            .values(data)
            .on_conflict_do_update(
                index_elements=['alias_name_norm'],
                set_={'seen_count': SkillAlias.seen_count + 1},
            )
        ),
    )


async def increase_skill_alias_seen_count(
    conn: AsyncConnection, data: Sequence[str]
) -> None:
    if not data:
        return

    await conn.execute(
        sa.update(SkillAlias)
        .where(SkillAlias.alias_name_norm.in_(data))
        .values(seen_count=SkillAlias.seen_count + 1)
    )


async def select_skill_lexicon_for_expand(conn: AsyncConnection, limit: int) -> list[str]:
    rows = await select_all(
        conn,
        stmt=(
            sa.select(SkillLexicon.skill_name)
            .where(
                SkillLexicon.expanded.is_(None),
                SkillLexicon.status.is_(None),
            )
            .limit(limit + 1)
            .order_by(SkillLexicon.date_created)
        ),
    )
    return [row['skill_name'] for row in rows]


async def update_skill_lexicon_expand(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    stmt = (
        sa.update(SkillLexicon)
        .where(
            SkillLexicon.skill_name == sa.bindparam('b_skill_name'),
            SkillLexicon.expanded.is_(None),
        )
        .values(expanded=sa.bindparam('b_expanded'))
    )
    rows = [data] if isinstance(data, dict) else data
    b_data = [
        {'b_skill_name': d['skill_name'], 'b_expanded': d['expanded']} for d in rows
    ]

    await conn.execute(stmt, b_data)


async def select_skill_lexicon_for_embed(
    conn: AsyncConnection, limit: int
) -> Sequence[RowMapping]:
    return await select_all(
        conn,
        stmt=(
            sa.select(SkillLexicon.skill_name, SkillLexicon.expanded)
            .where(
                SkillLexicon.expanded.isnot(None),
                SkillLexicon.expanded != '',
                SkillLexicon.expanded_vector.is_(None),
            )
            .limit(limit + 1)
            .order_by(SkillLexicon.skill_name)
        ),
    )


async def update_skill_lexicon_embed(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    stmt = (
        sa.update(SkillLexicon)
        .where(
            SkillLexicon.skill_name == sa.bindparam('b_skill_name'),
            SkillLexicon.expanded_vector.is_(None),
        )
        .values(
            expanded_vector=sa.bindparam('b_expanded_vector'),
            embedding_model=sa.bindparam('b_embedding_model'),
        )
    )
    rows = [data] if isinstance(data, dict) else data
    b_data = [
        {
            'b_skill_name': d['skill_name'],
            'b_expanded_vector': d['expanded_vector'],
            'b_embedding_model': d['embedding_model'],
        }
        for d in rows
    ]

    await conn.execute(stmt, b_data)


async def select_pending_skill_names(conn: AsyncConnection, limit: int) -> list[str]:
    rows = await select_all(
        conn,
        stmt=(
            sa.select(SkillLexicon.skill_name)
            .where(SkillLexicon.status == SkillLexiconStatus.pending)
            .order_by(SkillLexicon.date_created, SkillLexicon.skill_name)
            .limit(limit + 1)
        ),
    )
    return [row['skill_name'] for row in rows]


async def select_vacancy_titles_for_skills(
    conn: AsyncConnection, skill_names: Sequence[str], per_skill: int = 3
) -> dict[str, list[str]]:
    if not skill_names:
        return {}

    distinct_titles = (
        sa.select(VacancySkill.skill_name, Vacancy.title)
        .select_from(VacancySkill)
        .join(Vacancy, Vacancy.id == VacancySkill.vacancy_id)
        .where(VacancySkill.skill_name.in_(skill_names))
        .distinct()
    ).cte('distinct_titles')

    numbered = sa.select(
        distinct_titles.c.skill_name,
        distinct_titles.c.title,
        func.row_number()
        .over(
            partition_by=distinct_titles.c.skill_name,
            order_by=distinct_titles.c.title,
        )
        .label('rn'),
    ).cte('numbered_titles')

    rows = await select_all(
        conn,
        stmt=(
            sa.select(numbered.c.skill_name, numbered.c.title)
            .where(numbered.c.rn <= per_skill)
            .order_by(numbered.c.skill_name, numbered.c.rn)
        ),
    )

    result = defaultdict(list)
    for row in rows:
        result[row['skill_name']].append(row['title'])
    return result


async def select_canonical_skill_names(conn: AsyncConnection) -> list[str]:
    rows = await select_all(
        conn,
        stmt=(
            sa.select(SkillLexicon.skill_name)
            .where(SkillLexicon.status.is_(None))
            .order_by(SkillLexicon.skill_name)
        ),
    )
    return [row['skill_name'] for row in rows]


async def select_similar_canonical_skills(
    conn: AsyncConnection,
    skill_name_norm: str,
    vector: Sequence[float],
    spelling_limit: int = 3,
    meaning_limit: int = 5,
    exclude: Sequence[str] = (),
) -> list[str]:
    is_canonical = sa.and_(
        SkillLexicon.status.is_(None), SkillLexicon.skill_name.not_in(exclude)
    )
    # both directions
    spelling = func.greatest(
        func.word_similarity(skill_name_norm, SkillLexicon.skill_name_norm),
        func.word_similarity(SkillLexicon.skill_name_norm, skill_name_norm),
    )
    by_spelling = (
        sa.select(SkillLexicon.skill_name)
        .where(is_canonical)
        .order_by(spelling.desc(), SkillLexicon.skill_name)
        .limit(spelling_limit)
    )
    by_meaning = (
        sa.select(SkillLexicon.skill_name)
        .where(is_canonical, SkillLexicon.expanded_vector.is_not(None))
        .order_by(SkillLexicon.expanded_vector.cosine_distance(vector))
        .limit(meaning_limit)
    )

    rows = await select_all(conn, stmt=sa.union(by_spelling, by_meaning))
    return sorted(row['skill_name'] for row in rows)


async def select_skill_by_norm(conn: AsyncConnection, norm: str) -> LexiconSkill | None:
    row = await select_one(
        conn,
        stmt=sa.select(SkillLexicon.skill_name, SkillLexicon.status).where(
            SkillLexicon.skill_name_norm == norm
        ),
    )
    if row:
        return LexiconSkill(skill_name=row['skill_name'], status=row['status'])

    # an alias gives its canonical skill, a rejected alias has none
    row = await select_one(
        conn,
        stmt=(
            sa.select(
                SkillAlias.alias_name,
                SkillAlias.status.label('alias_status'),
                SkillLexicon.skill_name,
                SkillLexicon.status,
            )
            .outerjoin(SkillLexicon, SkillLexicon.skill_name == SkillAlias.skill_name)
            .where(SkillAlias.alias_name_norm == norm)
        ),
    )
    if not row:
        return None

    if row['alias_status'] == SkillAliasStatus.rejected:
        return LexiconSkill(skill_name=row['alias_name'], status=None, is_rejected=True)

    return LexiconSkill(skill_name=row['skill_name'], status=row['status'])


async def select_skill_by_norm_or_similar(
    conn: AsyncConnection, norm: str
) -> LexiconSkill | None:
    row = await select_skill_by_norm(conn, norm)
    if row:
        return row

    rows = await select_skill_lexicon_matches(conn, [norm])
    if rows:
        return LexiconSkill(skill_name=rows[0]['skill_name'], status=None)
    return None


SKILL_LEXICON_LOCK = 7_402_001


async def lock_skill_lexicon_shared(conn: AsyncConnection) -> None:
    await conn.execute(sa.select(func.pg_advisory_xact_lock_shared(SKILL_LEXICON_LOCK)))


async def lock_skill_lexicon(conn: AsyncConnection) -> None:
    await conn.execute(sa.select(func.pg_advisory_xact_lock(SKILL_LEXICON_LOCK)))


async def accept_pending_skill_lexicon(
    conn: AsyncConnection, skill_name: str, new_name: str
) -> None:
    await conn.execute(
        sa.update(SkillLexicon)
        .where(
            SkillLexicon.skill_name == skill_name,
            SkillLexicon.status == SkillLexiconStatus.pending,
        )
        .values(skill_name=new_name, status=None)
    )


async def delete_pending_skill_lexicon(conn: AsyncConnection, skill_name: str) -> None:
    await conn.execute(
        sa.delete(SkillLexicon).where(
            SkillLexicon.skill_name == skill_name,
            SkillLexicon.status == SkillLexiconStatus.pending,
        )
    )


async def rename_vacancy_skill(
    conn: AsyncConnection, from_name: str, to_name: str
) -> None:
    target = aliased(VacancySkill)
    await conn.execute(
        sa.update(VacancySkill)
        .where(
            VacancySkill.skill_name == from_name,
            ~sa.exists().where(
                target.skill_name == to_name,
                target.vacancy_id == VacancySkill.vacancy_id,
            ),
        )
        .values(skill_name=to_name)
    )


async def rename_profile_skill(
    conn: AsyncConnection, from_name: str, to_name: str
) -> None:
    target = aliased(ProfileSkill)
    await conn.execute(
        sa.update(ProfileSkill)
        .where(
            ProfileSkill.skill_name == from_name,
            ~sa.exists().where(
                target.skill_name == to_name,
                target.profile_id == ProfileSkill.profile_id,
            ),
        )
        .values(skill_name=to_name)
    )


async def insert_vacancy_skills(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    await conn.execute(insert(VacancySkill).values(data))


async def select_vacancy_for_chunk(
    conn: AsyncConnection, vacancy_id: str, *, lock: bool = False
) -> RowMapping | None:
    stmt = sa.select(Vacancy.id, Vacancy.title, Vacancy.description).where(
        Vacancy.id == vacancy_id
    )
    if lock:
        stmt = stmt.with_for_update()

    return await select_one(conn, stmt)


async def select_vacancy_chunk_state(
    conn: AsyncConnection, vacancy_id: str
) -> Sequence[RowMapping]:
    return await select_all(
        conn,
        stmt=(
            sa.select(
                VacancyChunk.id,
                VacancyChunk.content_hash,
                VacancyChunk.embedding.is_(None).label('needs_embed'),
            )
            .where(VacancyChunk.vacancy_id == vacancy_id)
            .order_by(VacancyChunk.fragment)
        ),
    )


async def update_vacancy_chunk(
    conn: AsyncConnection, chunk_id: str, data: DataDict
) -> None:
    await conn.execute(
        sa.update(VacancyChunk).values(data).where(VacancyChunk.id == chunk_id)
    )


async def delete_vacancy_chunks_from(
    conn: AsyncConnection, vacancy_id: str, from_: int
) -> None:
    await conn.execute(
        statement=(
            sa.delete(VacancyChunk).where(
                VacancyChunk.vacancy_id == vacancy_id, VacancyChunk.fragment >= from_
            )
        )
    )


async def insert_vacancy_chunks(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    await conn.execute(insert(VacancyChunk).values(data))


async def select_vacancy_chunks_for_embed(
    conn: AsyncConnection, limit: int
) -> Sequence[RowMapping]:
    return await select_all(
        conn,
        stmt=(
            sa.select(VacancyChunk.id, VacancyChunk.content, VacancyChunk.content_hash)
            .where(VacancyChunk.embedding.is_(None))
            .order_by(VacancyChunk.id)
            .limit(limit + 1)
        ),
    )


async def update_vacancy_chunk_embed(conn: AsyncConnection, data: list[DataDict]) -> int:
    stmt = (
        sa.update(VacancyChunk)
        .where(
            VacancyChunk.id == sa.bindparam('b_id'),
            VacancyChunk.content_hash == sa.bindparam('b_content_hash'),
            VacancyChunk.embedding.is_(None),
        )
        .values(
            embedding=sa.bindparam('b_embedding'),
            embedding_model=sa.bindparam('b_embedding_model'),
        )
    )
    saved = 0
    for item in data:
        result = await conn.execute(
            stmt,
            {
                'b_id': item['id'],
                'b_content_hash': item['content_hash'],
                'b_embedding': item['embedding'],
                'b_embedding_model': item['embedding_model'],
            },
        )
        saved += result.rowcount
    return saved


def _build_params(params: HybridSearchSchema) -> Iterator[sa.ColumnElement[bool]]:
    if params.exp:
        yield Vacancy.experience <= params.exp * 12.0

    if params.salary_min:
        yield (
            sa.or_(
                Vacancy.salary_min >= params.salary_min, Vacancy.salary_level.isnot(None)
            )
        )

    if params.eng_lvl:
        yield Vacancy.english_level <= params.eng_lvl


async def select_vacancies_for_bm25(
    conn: AsyncConnection, keywords: Iterable[str], params: HybridSearchSchema
) -> Sequence[RowMapping]:
    match = func.regexp_matches(
        Vacancy.title + ' ' + Vacancy.description, TOKEN_RE, 'gi', type_=ARRAY(sa.Text)
    ).column_valued('m')

    tokenized = (
        sa.select(
            Vacancy.id,
            func.array(
                sa.select(func.lower(match[1])).correlate(Vacancy).scalar_subquery(),
                type_=ARRAY(sa.Text),
            ).label('tokens'),
        )
        .where(Vacancy.status == VacancyStatus.active, *_build_params(params))
        .cte('tokenized')
    )
    all_info = sa.select(
        tokenized.c.id,
        tokenized.c.tokens,
        func.count().over().label('total_count'),
        func.avg(func.coalesce(func.array_length(tokenized.c.tokens, 1), 0))
        .over()
        .label('avg_length'),
    ).cte('all_info')

    return await select_all(
        conn, stmt=sa.select(all_info).where(all_info.c.tokens.overlap(keywords))
    )


async def select_vacancy_similarities(
    conn: AsyncConnection, embed_query: Iterable[float], params: HybridSearchSchema
) -> Sequence[RowMapping]:
    similarity = 1 - VacancyChunk.embedding.cosine_distance(embed_query)
    cos_sim = (
        sa.select(VacancyChunk.vacancy_id, similarity.label('similarity'))
        .join(Vacancy, Vacancy.id == VacancyChunk.vacancy_id)
        .where(Vacancy.status == VacancyStatus.active, *_build_params(params))
        .cte('cos_sim')
    )

    max_similarity = func.max(cos_sim.c.similarity).label('similarity')

    return await select_all(
        conn,
        stmt=(
            sa.select(cos_sim.c.vacancy_id, max_similarity)
            .where(cos_sim.c.similarity > 0.3)
            .group_by(cos_sim.c.vacancy_id)
            .order_by(max_similarity.desc())
            .limit(params.top_k * 2)
        ),
    )


async def select_profile_status(
    conn: AsyncConnection, profile_id: str
) -> RowMapping | None:
    return await select_one(
        conn, stmt=(sa.select(Profile.status).where(Profile.id == profile_id))
    )


async def select_profile_for_scoring(conn: AsyncConnection) -> RowMapping | None:
    return await select_one(
        conn,
        stmt=(
            sa.select(
                Profile.id,
                Profile.name,
                Profile.job_families,
                Profile.english_level,
                Profile.experience,
                Profile.seniority,
            ).where(Profile.status == ProfileStatus.ready, Profile.is_selected.is_(True))
        ),
    )


async def select_profile(conn: AsyncConnection, profile_id: str) -> RowMapping | None:
    return await select_one(
        conn,
        stmt=(
            sa.select(
                Profile.id,
                Profile.name,
                Profile.text,
                Profile.job_families,
                Profile.experience,
                Profile.english_level,
                Profile.seniority,
                Profile.status,
                Profile.is_selected,
            ).where(Profile.id == profile_id)
        ),
    )


async def select_all_profiles(conn: AsyncConnection) -> Sequence[RowMapping]:
    return await select_all(
        conn,
        stmt=(
            sa.select(
                Profile.id,
                Profile.name,
                Profile.job_families,
                Profile.status,
                Profile.date_created,
                Profile.is_selected,
            ).order_by(Profile.date_created.desc())
        ),
    )


async def select_profile_skills(
    conn: AsyncConnection, profile_id: str
) -> Sequence[RowMapping]:
    return await select_all(
        conn,
        stmt=(
            sa.select(
                ProfileSkill.skill_name,
                ProfileSkill.depth,
            )
            .where(ProfileSkill.profile_id == profile_id)
            .order_by(ProfileSkill.depth.desc())
        ),
    )


async def select_pending_profile_id(conn: AsyncConnection) -> str | None:
    row = await select_one(
        conn,
        stmt=(
            sa.select(Profile.id)
            .where(Profile.status == ProfileStatus.pending)
            .order_by(Profile.date_created)
        ),
    )
    return row['id'] if row else None


async def insert_new_profile(conn: AsyncConnection, data: DataDict) -> str:
    row = await select_one(
        conn, stmt=(insert(Profile).values(data).returning(Profile.id))
    )
    assert row
    return row['id']


async def update_profile(conn: AsyncConnection, profile_id: str, data: DataDict) -> None:
    if data.get('is_selected'):
        stmt = (
            sa.update(Profile)
            .values(is_selected=False)
            .where(Profile.is_selected.is_(True))
        )
        await conn.execute(stmt)

    stmt = sa.update(Profile).values(data).where(Profile.id == profile_id)
    await conn.execute(stmt)


async def delete_profile(conn: AsyncConnection, profile_id: str) -> None:
    await conn.execute(sa.delete(Profile).where(Profile.id == profile_id))


async def insert_profile_skills(
    conn: AsyncConnection, data: DataDict | list[DataDict]
) -> None:
    await conn.execute(insert(ProfileSkill).values(data))


async def select_profile_extract_info(
    conn: AsyncConnection, profile_id: str
) -> RowMapping | None:
    return await select_one(
        conn,
        stmt=(
            sa.select(
                Profile.text,
                Profile.raw_response,
                Profile.status,
                sa.func.count(ProfileSkill.id).label('skill_count'),
            )
            .select_from(
                Profile.__table__.join(
                    ProfileSkill,
                    Profile.id == ProfileSkill.profile_id,
                    isouter=True,
                )
            )
            .where(Profile.id == profile_id)
            .group_by(Profile.id)
        ),
    )
