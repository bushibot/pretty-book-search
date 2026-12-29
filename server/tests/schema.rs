//! The schema must reject, by itself, the things that caused the
//! 2026-12-29 incident - with no application code involved. These are
//! structural safeguards (P4): they hold even against a hand-run UPDATE,
//! a future migration, or a caller that forgets the rule.

use sqlx::sqlite::SqlitePoolOptions;
use sqlx::{Executor, SqlitePool};

async fn fresh() -> SqlitePool {
    let pool = SqlitePoolOptions::new()
        .max_connections(1)
        .connect("sqlite::memory:")
        .await
        .expect("open in-memory db");
    pool.execute("PRAGMA foreign_keys=ON").await.unwrap();
    sqlx::migrate!("./migrations").run(&pool).await.expect("migrate");
    let now = "2026-12-29T23:00:00Z";
    sqlx::query("INSERT INTO users VALUES ('abs-u-1','ada',1,?1,?1)")
        .bind(now).execute(&pool).await.unwrap();
    sqlx::query("INSERT INTO users VALUES ('abs-u-2','finn',0,?1,?1)")
        .bind(now).execute(&pool).await.unwrap();
    pool
}

const REQ: &str = "INSERT INTO requests \
 (source_id,book_type,title,author,actor_kind,actor_user_id,actor_follow_id,actor_job,\
  audience_kind,audience_user_id,state,created_at,updated_at) VALUES ";

#[tokio::test]
async fn everyone_cannot_be_a_user() {
    let db = fresh().await;
    let r = sqlx::query("INSERT INTO users VALUES ('Everyone','Everyone',0,'t','t')")
        .execute(&db).await;
    assert!(r.is_err(), "'Everyone' must not be insertable as an identity");
}

#[tokio::test]
async fn a_follow_cannot_exist_without_a_real_owner() {
    let db = fresh().await;
    // The August 2026 bulk seed: 97 follows stamped 'Everyone'.
    let bulk = sqlx::query(
        "INSERT INTO follows (owner_id,kind,subject,created_at) VALUES ('Everyone','author','Arthur Conan Doyle','t')")
        .execute(&db).await;
    assert!(bulk.is_err(), "the bulk seed must be impossible to write");

    let null_owner = sqlx::query(
        "INSERT INTO follows (owner_id,kind,subject,created_at) VALUES (NULL,'author','Clarke','t')")
        .execute(&db).await;
    assert!(null_owner.is_err(), "a follow must have an owner");
}

#[tokio::test]
async fn a_request_has_exactly_one_actor() {
    let db = fresh().await;
    sqlx::query("INSERT INTO follows (id,owner_id,kind,subject,created_at) VALUES (1,'abs-u-1','author','Dan Willis','t')")
        .execute(&db).await.unwrap();

    for (label, vals) in [
        ("person with no id",      "('A1','audiobook','T','A','person',NULL,NULL,NULL,'everyone',NULL,'requested','t','t')"),
        ("person and a follow",    "('A2','audiobook','T','A','person','abs-u-1',1,NULL,'everyone',NULL,'requested','t','t')"),
        ("watchlist with user id", "('A3','audiobook','T','A','watchlist','abs-u-1',NULL,NULL,'everyone',NULL,'requested','t','t')"),
        ("audience person, no id", "('A5','audiobook','T','A','person','abs-u-1',NULL,NULL,'person',NULL,'requested','t','t')"),
    ] {
        let r = sqlx::query(&format!("{REQ}{vals}")).execute(&db).await;
        assert!(r.is_err(), "{label} must be rejected");
    }
}

#[tokio::test]
async fn an_unknown_state_cannot_be_stored() {
    let db = fresh().await;
    // 'wanted' was a real state in the old schema. Storing a state the code
    // does not know is how 2,288 archived rows came back to life.
    let r = sqlx::query(&format!(
        "{REQ}('A4','audiobook','T','A','person','abs-u-1',NULL,NULL,'everyone',NULL,'wanted','t','t')"))
        .execute(&db).await;
    assert!(r.is_err(), "an unrecognised state must not be storable");
}

#[tokio::test]
async fn every_machine_request_resolves_to_a_person() {
    let db = fresh().await;
    sqlx::query("INSERT INTO follows (id,owner_id,kind,subject,created_at) VALUES (1,'abs-u-1','author','Dan Willis','t')")
        .execute(&db).await.unwrap();
    // The exact case from the incident: a watchlist request for the book a
    // person actually asked for.
    sqlx::query(&format!(
        "{REQ}('B2','audiobook','Curse of the Phoenix','Dan Willis','watchlist',NULL,1,NULL,'everyone',NULL,'requested','t','t')"))
        .execute(&db).await.unwrap();

    let who: (String,) = sqlx::query_as(
        "SELECT COALESCE(u.username, fo.username)
           FROM requests r
           LEFT JOIN users u   ON u.id = r.actor_user_id
           LEFT JOIN follows f ON f.id = r.actor_follow_id
           LEFT JOIN users fo  ON fo.id = f.owner_id
          WHERE r.source_id = 'B2'")
        .fetch_one(&db).await.unwrap();
    assert_eq!(who.0, "ada", "a watchlist request must resolve to its subscriber");
}

#[tokio::test]
async fn a_second_asker_is_recorded_not_substituted() {
    let db = fresh().await;
    sqlx::query(&format!(
        "{REQ}('B1','audiobook','Thicker Than Water','Dan Willis','person','abs-u-1',NULL,NULL,'everyone',NULL,'requested','t','t')"))
        .execute(&db).await.unwrap();
    sqlx::query(
        "INSERT INTO request_interest (request_id,actor_kind,actor_user_id,noted_at)
         SELECT id,'person','abs-u-2','t' FROM requests WHERE source_id='B1'")
        .execute(&db).await.unwrap();

    let author: (String,) = sqlx::query_as(
        "SELECT actor_user_id FROM requests WHERE source_id='B1'").fetch_one(&db).await.unwrap();
    assert_eq!(author.0, "abs-u-1", "the original author must be untouched");
    let n: (i64,) = sqlx::query_as("SELECT COUNT(*) FROM request_interest").fetch_one(&db).await.unwrap();
    assert_eq!(n.0, 1, "the second asker is recorded alongside");
}
