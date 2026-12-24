use std::fmt::Write;

use futures_util::TryStreamExt;
use postgres::types::Type;
use tokio_postgres::{Client, Error, Row};

use crate::wire_exec::{
    PgRawBytes, PgUnnamedParam, decode_pg_binary_array_nd, pg_type_from_hint_oid,
};

#[derive(Default)]
struct TextProjection {
    sql: String,
    params: Vec<(PgUnnamedParam, Type)>,
}

impl TextProjection {
    fn push_value(&mut self, ty: &Type, raw: &[u8]) -> Option<()> {
        match *ty {
            Type::RECORD => {
                self.sql.push_str("ROW(");
                let (count, mut fields) = raw.split_first_chunk()?;
                for i in 0..u32::from_be_bytes(*count) {
                    if i > 0 {
                        self.sql.push(',');
                    }
                    let (oid, rest) = fields.split_first_chunk()?;
                    let (len, rest) = rest.split_first_chunk()?;
                    let len = i32::from_be_bytes(*len);
                    if len == -1 {
                        self.sql.push_str("NULL");
                        fields = rest;
                    } else {
                        let (value, rest) = rest.split_at_checked(usize::try_from(len).ok()?)?;
                        let ty = pg_type_from_hint_oid(u32::from_be_bytes(*oid));
                        self.push_value(&ty, value)?;
                        fields = rest;
                    }
                }
                self.sql.push(')');
                fields.is_empty().then_some(())
            }
            Type::RECORD_ARRAY => {
                let (_, dims, values) = decode_pg_binary_array_nd(raw)?;
                if dims.is_empty() {
                    self.sql.push_str("ARRAY[]::pg_catalog.record[]");
                } else {
                    self.sql.push_str("ARRAY");
                    self.push_records(&dims, &mut values.into_iter())?;
                }
                Some(())
            }
            _ => {
                self.params
                    .push((PgUnnamedParam::Bytes(raw.to_vec()), ty.clone()));
                write!(self.sql, "${}", self.params.len()).ok()
            }
        }
    }

    fn push_records<'a>(
        &mut self,
        dims: &[usize],
        values: &mut impl Iterator<Item = Option<&'a [u8]>>,
    ) -> Option<()> {
        self.sql.push('[');
        for i in 0..dims[0] {
            if i > 0 {
                self.sql.push(',');
            }
            if dims.len() > 1 {
                self.push_records(&dims[1..], values)?;
            } else if let Some(value) = values.next()? {
                self.push_value(&Type::RECORD, value)?;
            } else {
                self.sql.push_str("NULL");
            }
        }
        self.sql.push(']');
        Some(())
    }

    fn push_row(&mut self, row: &Row, columns: &[usize]) -> Result<bool, Error> {
        self.sql.push_str(if self.sql.is_empty() {
            "VALUES ("
        } else {
            ",("
        });
        for (idx, &col) in columns.iter().enumerate() {
            if idx > 0 {
                self.sql.push(',');
            }
            if let Some(raw) = row.try_get::<_, Option<PgRawBytes>>(col)? {
                self.sql.push_str("pg_catalog.format('%s',");
                if self
                    .push_value(row.columns()[col].type_(), &raw.0)
                    .is_none()
                {
                    return Ok(false);
                }
                self.sql.push(')');
            } else {
                self.sql.push_str("NULL::pg_catalog.text");
            }
        }
        self.sql.push(')');
        Ok(true)
    }

    async fn fetch(self, client: &Client, rows: &mut Vec<Row>) -> Result<(), Error> {
        let stream = client.query_typed_raw(&self.sql, self.params).await?;
        let mut stream = std::pin::pin!(stream);
        while let Some(row) = stream.try_next().await? {
            rows.push(row);
        }
        Ok(())
    }
}

pub(crate) async fn format_pg_result_columns(
    client: &Client,
    rows: &[Row],
    columns: &[usize],
) -> Result<Option<Vec<Row>>, Error> {
    let mut formatted = Vec::with_capacity(rows.len());
    let mut batch = TextProjection::default();
    for row in rows {
        let start = (batch.sql.len(), batch.params.len());
        if !batch.push_row(row, columns)? {
            return Ok(None);
        }
        if batch.params.len() > usize::from(u16::MAX) {
            if start.0 == 0 {
                return Ok(None);
            }
            batch.sql.truncate(start.0);
            batch.params.truncate(start.1);
            batch.fetch(client, &mut formatted).await?;
            batch = TextProjection::default();
            if !batch.push_row(row, columns)? || batch.params.len() > usize::from(u16::MAX) {
                return Ok(None);
            }
        }
    }
    batch.fetch(client, &mut formatted).await?;
    Ok(Some(formatted))
}
